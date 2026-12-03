"""Process catalog and store policy Outbox events in one polling process."""

import argparse
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
import json
import logging
import os
import re
import signal
from threading import Event

from neo4j.exceptions import DriverError, Neo4jError
import psycopg
from psycopg.rows import dict_row

from pipelines.database_config import load_database_env
from app.embedding import EmbeddingReleaseError, get_encoder
from pipelines.vector_index import policy

from . import outbox
from .catalog import read_aggregate
from .neo4j_io import ensure_constraint, neo4j_session, reconcile, update_product, verify_domain, verify_projection
from .projection import NAMESPACE, load_domain, node_key, project
from .run import DOMAIN_VERSION, PROJECT


LOG = logging.getLogger("catalog_outbox")
SYNC_CONSTRAINT = "CREATE CONSTRAINT cpkg_sync_key IF NOT EXISTS FOR (n:CPKGSync) REQUIRE n.key IS UNIQUE"


@dataclass(frozen=True)
class Config:
    poll_seconds: int = 3600
    batch_size: int = 10
    lease_seconds: int = 120
    retry_seconds: int = 5
    retry_max_seconds: int = 300
    max_attempts: int = 8

    @classmethod
    def from_env(cls):
        def number(name, default, maximum):
            raw = os.environ.get("OUTBOX_" + name, str(default))
            if not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= maximum:
                raise ValueError("Invalid OUTBOX_" + name)
            return int(raw)

        cfg = cls(number("POLL_INTERVAL_SECONDS", cls.poll_seconds, 3600), number("BATCH_SIZE", 10, 100),
                  number("LEASE_SECONDS", 120, 3600), number("RETRY_SECONDS", 5, 3600),
                  number("RETRY_MAX_SECONDS", 300, 86400), number("MAX_ATTEMPTS", 8, 100))
        if cfg.retry_max_seconds < cfg.retry_seconds:
            raise ValueError("OUTBOX_RETRY_MAX_SECONDS must be at least OUTBOX_RETRY_SECONDS")
        return cfg


class InvalidEvent(ValueError):
    pass


def target(event):
    payload = event["payload"]
    aggregate = event["aggregateId"]
    if not isinstance(payload, dict) or payload.get("schemaVersion") != 1:
        raise InvalidEvent("Unsupported Outbox payload version")
    if aggregate and payload.get("productId") == aggregate and not aggregate.startswith("catalog:"):
        return "product", aggregate
    kind, ident = payload.get("entity"), payload.get("entityId")
    if (event["eventType"] == "PRODUCT_CHANGED" and kind in ("category", "attribute-value")
            and isinstance(ident, str) and ident and aggregate == f"catalog:{kind}:{ident}"):
        return kind, ident
    raise InvalidEvent("Outbox aggregate does not match the catalog payload")


def safe_error(exc):
    if isinstance(exc, InvalidEvent):
        return str(exc)
    code = getattr(exc, "sqlstate", None) or getattr(exc, "code", None)
    suffix = f" ({code})" if isinstance(code, str) and re.fullmatch(r"[\w.]{1,150}", code, re.ASCII) else ""
    if isinstance(exc, (Neo4jError, DriverError)):
        return "Neo4j transaction failed: " + type(exc).__name__ + suffix
    if isinstance(exc, psycopg.Error):
        return "PostgreSQL operation failed: " + type(exc).__name__ + suffix
    if isinstance(exc, ValueError):
        return "Catalog, Domain or policy projection validation failed"
    return "Worker failure: " + type(exc).__name__


def sync_event(tx, event, conn, domain, namespace):
    """Serialize snapshot acquisition and graph writes across overlapping catalog aggregates."""
    kind, ident = target(event)
    tx.run("""
        MERGE (n:CPKGSync {key: $key})
        SET n.lockCounter = coalesce(n.lockCounter, 0) + 1
    """, key=namespace + "/lock").consume()
    cursor = namespace + "/event/" + event["aggregateId"]
    previous = tx.run("MATCH (c:CPKGSync {key: $key}) RETURN c.version AS version", key=cursor).single()
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if not outbox.owned(conn, event):
            return "lost_lease"
        if previous and previous["version"] >= event["aggregateVersion"]:
            return "already_applied"
        rows = read_aggregate(conn, kind, ident)

    graph = project(rows, domain, namespace)
    if kind == "product":
        update_product(tx, graph, ident)
    else:
        table = "categories" if kind == "category" else "values"
        key = node_key(namespace, table, ident)
        reconcile(tx, graph, existing_keys=[key], edge_owners=[key])
        verify_projection(tx, graph, [key])

    tx.run("""
        MERGE (c:CPKGSync {key: $key})
        SET c.namespace = $ns, c.aggregateId = $aggregate, c.version = $version
    """, key=cursor, ns=namespace, aggregate=event["aggregateId"], version=event["aggregateVersion"]).consume()
    return "applied"


class Worker:
    def __init__(self, dsn, domain, config, stop, *, no_auth=False, namespace=NAMESPACE,
                 scopes=("product",), encoder=None):
        self.dsn, self.domain, self.config, self.stop = dsn, domain, config, stop
        self.no_auth, self.namespace = no_auth, namespace
        self.scopes, self.encoder = scopes, encoder

    def drain(self):
        """Drain all currently claimable batches, including on startup."""
        totals = Counter()
        for scope in self.scopes:
            totals.update(self.drain_scope(scope))
        return dict(totals)

    def drain_scope(self, scope):
        totals = Counter()
        with ExitStack() as stack:
            session = None
            if scope == "policy":
                try:
                    session = stack.enter_context(neo4j_session(self.no_auth))
                    session.execute_read(policy.worker_ready, self.encoder.profile)
                except (EmbeddingReleaseError, DriverError, Neo4jError) as exc:
                    LOG.warning("Policy Outbox paused: %s", str(exc) if isinstance(exc, EmbeddingReleaseError) else safe_error(exc))
                    return {"blocked": 1}
            conn = stack.enter_context(psycopg.connect(self.dsn, connect_timeout=8, autocommit=True, row_factory=dict_row))
            conn.execute("SET TIME ZONE 'UTC'")
            while not self.stop.is_set():
                batch, exhausted = outbox.claim(conn, self.config, scope)
                totals["dead"] += exhausted
                totals["claimed"] += len(batch)
                if not batch:
                    if exhausted == self.config.batch_size:
                        continue
                    break
                for event in batch:
                    if self.stop.is_set():
                        outbox.release(conn, event)
                        continue
                    if not outbox.renew(conn, event, self.config.lease_seconds):
                        totals["lost_lease"] += 1
                        continue
                    try:
                        if scope == "product":
                            target(event)
                        if session is None:
                            with ExitStack() as opening:
                                candidate = opening.enter_context(neo4j_session(self.no_auth))
                                if scope == "product":
                                    candidate.execute_read(verify_domain, self.domain)
                                    ensure_constraint(candidate)
                                    candidate.run(SYNC_CONSTRAINT).consume()
                                stack.enter_context(opening.pop_all())
                            session = candidate
                        if scope == "policy":
                            outcome = policy.sync_event(session, conn, event, self.encoder, self.config.lease_seconds)
                        else:
                            outcome = session.execute_write(sync_event, event, conn, self.domain, self.namespace)
                    except EmbeddingReleaseError as exc:
                        outbox.release(conn, event)
                        totals["blocked"] += 1
                        LOG.warning("Policy Outbox paused: %s", str(exc))
                        continue
                    except (DriverError, Neo4jError, psycopg.Error, ValueError, OSError, RuntimeError, ImportError) as exc:
                        reason = safe_error(exc)
                        state = outbox.retry(conn, event, self.config, reason)
                        totals[state] += 1
                        LOG.warning("event=%s attempt=%d state=%s reason=%s",
                                    event["id"], event["attempts"], state, reason)
                        continue
                    if outcome == "lost_lease" or not outbox.acknowledge(conn, event):
                        totals["lost_lease"] += 1
                    else:
                        totals["processed"] += 1
                        totals[outcome] += 1
                if totals["blocked"]:
                    break
        return dict(totals)

    def run(self):
        while not self.stop.is_set():
            try:
                summary = self.drain()
                if any(summary.values()):
                    LOG.info("batch summary %s", json.dumps(summary))
            except psycopg.Error as exc:
                LOG.error("%s; next poll in %d seconds", safe_error(exc), self.config.poll_seconds)
            self.stop.wait(self.config.poll_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="drain ready events and exit")
    parser.add_argument("--scope", choices=("product", "policy", "all"), default="all")
    parser.add_argument("--no-auth", action="store_true", help="allow unauthenticated Neo4j on loopback")
    args = parser.parse_args()
    load_database_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("neo4j.notifications").setLevel(logging.WARNING)
    if os.environ.get("OUTBOX_WORKER_ENABLED", "false").lower() != "true":
        LOG.info("Catalog Outbox Worker disabled")
        return 0
    dsn = os.environ.get("CPKG_POSTGRES_DSN")
    if not dsn:
        raise ValueError("CPKG_POSTGRES_DSN is required")
    scopes = tuple(outbox.EVENTS) if args.scope == "all" else (args.scope,)
    domain = (load_domain(PROJECT / "data/releases", os.environ.get("CPKG_DOMAIN_VERSION", DOMAIN_VERSION))
              if "product" in scopes else None)
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    worker = Worker(dsn, domain, Config.from_env(), stop, no_auth=args.no_auth,
                    scopes=scopes, encoder=get_encoder() if "policy" in scopes else None)
    if args.once:
        report = worker.drain()
        print(json.dumps(report))
        return int(any(report.get(key) for key in ("pending", "dead", "lost_lease", "blocked")))
    worker.run()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except psycopg.Error as exc:
        raise SystemExit(safe_error(exc)) from None
    except ValueError as exc:
        # Configuration and release validation messages contain only field names.
        raise SystemExit(str(exc)) from None
