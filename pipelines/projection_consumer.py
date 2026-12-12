"""Deliver RabbitMQ projection events to the existing Neo4j projections."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import time

import certifi
import pika

from app.embedding import get_encoder
from pipelines.commerce import catalog_projection_snapshot, policy_snapshot, projection_version
from pipelines.database_config import load_database_env
from pipelines.product_graph import events as catalog
from pipelines.product_graph.neo4j_io import ensure_constraint, neo4j_session, verify_domain
from pipelines.product_graph.projection import NAMESPACE, load_domain
from pipelines.product_graph.run import DOMAIN_VERSION
from pipelines.vector_index import policy

LOG = logging.getLogger(__name__)
SCOPES = {
    "product-kg": ("catalog", "PRODUCT", {"PRODUCT_CHANGED", "PRODUCT_REMOVED"}),
    "policy-vector": ("policy", "STORE_POLICY", policy.POLICY_EVENTS),
}
RETRY_DELAYS_MS = (5_000, 30_000, 120_000)
QUORUM = {"x-queue-type": "quorum"}
RELIABLE_DEAD_LETTER = {
    **QUORUM, "x-overflow": "reject-publish", "x-dead-letter-strategy": "at-least-once",
    "x-dead-letter-exchange": "",
}


def queue_name(scope):
    return f"ceramic.projection.{scope}.v1"


def declare(channel, queue, delays=RETRY_DELAYS_MS):
    channel.queue_declare(queue + ".dlq", durable=True, arguments=QUORUM)
    channel.queue_declare(queue, durable=True, arguments={
        **RELIABLE_DEAD_LETTER, "x-single-active-consumer": True, "x-delivery-limit": 20,
        "x-dead-letter-routing-key": queue + ".dlq",
    })
    for retry, delay in enumerate(delays, 1):
        channel.queue_declare(f"{queue}.retry.{retry}", durable=True, arguments={
            **RELIABLE_DEAD_LETTER, "x-message-ttl": delay, "x-dead-letter-routing-key": queue,
        })


def decode(body, scope):
    source, aggregate_type, event_types = SCOPES[scope]
    try:
        event = json.loads(body)
        if (not isinstance(event, dict) or type(event.get("schemaVersion")) is not int or
                event["schemaVersion"] != 1 or event.get("source") != source or
                event.get("aggregateType") != aggregate_type or event.get("eventType") not in event_types or
                not isinstance(event.get("eventId"), str) or not event["eventId"].startswith(source + ":") or
                len(event["eventId"]) <= len(source) + 1 or len(event["eventId"]) > 200 or
                not isinstance(event.get("aggregateId"), str) or not 1 <= len(event["aggregateId"]) <= 256):
            raise ValueError
        event["aggregateVersion"] = projection_version(event.get("aggregateVersion"))
        if event["aggregateVersion"] < 1:
            raise ValueError
        (catalog.target if source == "catalog" else policy.event_target)(event)
        return event
    except (ValueError, TypeError, RuntimeError, KeyError) as exc:
        raise catalog.InvalidEvent("Invalid projection message") from exc


def projection(scope):
    if scope == "product-kg":
        version = os.environ.get("CPKG_DOMAIN_VERSION", DOMAIN_VERSION)
        domain = load_domain(Path(__file__).resolve().parents[1] / "data/releases", version)
        with neo4j_session() as session:
            session.execute_read(verify_domain, domain)
            ensure_constraint(session)
            session.run(catalog.SYNC_CONSTRAINT).consume()

        def apply(event):
            with neo4j_session() as session:
                return session.execute_write(catalog.project_event, event, catalog_projection_snapshot, domain, NAMESPACE)
    else:
        encoder = get_encoder()
        with neo4j_session() as session:
            session.execute_read(policy.worker_ready, encoder.profile)

        def apply(event):
            policy_id = policy.event_target(event)

            def read_snapshot(ident):
                rows, version = policy_snapshot(ident)
                if rows and rows[0]["code"] != event["payload"]["code"]:
                    raise ValueError("Policy snapshot code differs from event")
                if (version == event["aggregateVersion"] and
                        bool(rows) != (event["eventType"] == "STORE_POLICY_PUBLISHED")):
                    raise ValueError("Policy snapshot state differs from event")
                return rows, version

            with neo4j_session() as session:
                session.execute_read(policy.worker_ready, encoder.profile)
                result = session.execute_write(policy.project_publication, policy_id, encoder, read_snapshot,
                                               min_version=event["aggregateVersion"])
                return result["outcome"]

    return apply


def handle(channel, method, properties, body, scope, apply):
    queue = queue_name(scope)
    headers = properties.headers or {}
    attempt = headers.get("projection-retry", 0)
    event = None
    try:
        if type(attempt) is not int or not 0 <= attempt <= len(RETRY_DELAYS_MS):
            raise catalog.InvalidEvent("Invalid retry header")
        event = decode(body, scope)
    except catalog.InvalidEvent:
        destination = queue + ".dlq"
        error = "invalid_message"
    else:
        try:
            outcome = apply(event)
            if outcome not in {"applied", "already_applied"}:
                raise RuntimeError("Projection was not applied")
        except Exception as exc:
            error = type(exc).__name__
            destination = (f"{queue}.retry.{attempt + 1}" if attempt < len(RETRY_DELAYS_MS)
                           else queue + ".dlq")
        else:
            channel.basic_ack(method.delivery_tag)
            return

    retry = attempt + 1 if destination != queue + ".dlq" else attempt
    safe_headers = {"projection-error": error}
    if type(retry) is int:
        safe_headers["projection-retry"] = retry
    # Confirm the persistent retry/DLQ copy before ACKing the original.
    # A failed confirm leaves the original unacked for redelivery.
    channel.basic_publish("", destination, body, mandatory=True, properties=pika.BasicProperties(
        content_type="application/json", delivery_mode=2,
        message_id=event["eventId"] if event else None, headers=safe_headers,
    ))
    channel.basic_ack(method.delivery_tag)
    LOG.warning("%s delivery moved to %s (%s), event=%r", scope, destination, error,
                event["eventId"] if event else None)


def parameters():
    raw = os.environ.get("PROJECTION_RABBITMQ_URL", "").strip()
    try:
        if not raw.startswith(("amqp://", "amqps://")):
            raise ValueError
        if raw.startswith("amqps://"):
            os.environ.setdefault("SSL_CERT_FILE", certifi.where())
        result = pika.URLParameters(raw)
    except (ValueError, TypeError):
        raise ValueError("Check PROJECTION_RABBITMQ_URL") from None
    result.heartbeat = 15
    result.blocked_connection_timeout = 15
    result.socket_timeout = 5
    result.stack_timeout = 10
    return result


def consume(connection, scope, apply):
    queue = queue_name(scope)
    channel = connection.channel()
    declare(channel, queue)
    channel.confirm_delivery()
    channel.basic_qos(prefetch_count=1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        def process(event):
            future = executor.submit(apply, event)
            while not future.done():
                # Keep AMQP heartbeats alive during HTTP, Neo4j or embedding work.
                connection.process_data_events(time_limit=0.25)
            return future.result()

        for method, properties, body in channel.consume(queue, auto_ack=False):
            handle(channel, method, properties, body, scope, process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", choices=SCOPES)
    parser.add_argument("--declare-only", action="store_true", help="declare AMQP queues without opening Neo4j")
    args = parser.parse_args()
    load_database_env()
    logging.basicConfig(level=logging.INFO)
    config = parameters()
    if args.declare_only:
        with pika.BlockingConnection(config) as connection:
            declare(connection.channel(), queue_name(args.scope))
        return
    apply = projection(args.scope)
    delay = 1
    while True:
        started = time.monotonic()
        try:
            with pika.BlockingConnection(config) as connection:
                consume(connection, args.scope, apply)
        except (pika.exceptions.AMQPError, OSError) as exc:
            if time.monotonic() - started >= 30:
                delay = 1
            LOG.warning("%s broker connection interrupted (%s); retry in %ss", args.scope, type(exc).__name__, delay)
            time.sleep(delay)
            delay = min(delay * 2, 30)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit(f"Projection consumer could not start or stopped ({type(exc).__name__}). Check configuration.") from None
