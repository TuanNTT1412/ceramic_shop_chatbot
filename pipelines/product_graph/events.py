"""Apply Catalog events with the existing Product KG projection and checkpoint."""

from .neo4j_io import reconcile, update_product, verify_projection
from .projection import node_key, project

SYNC_CONSTRAINT = "CREATE CONSTRAINT cpkg_sync_key IF NOT EXISTS FOR (n:CPKGSync) REQUIRE n.key IS UNIQUE"


class InvalidEvent(ValueError):
    pass


def target(event):
    payload = event["payload"]
    aggregate = event["aggregateId"]
    if not isinstance(payload, dict) or type(payload.get("schemaVersion")) is not int or payload["schemaVersion"] != 1:
        raise InvalidEvent("Unsupported Catalog payload version")
    if aggregate and payload.get("productId") == aggregate and not aggregate.startswith("catalog:"):
        return "product", aggregate
    kind, ident = payload.get("entity"), payload.get("entityId")
    if (event["eventType"] == "PRODUCT_CHANGED" and kind in ("category", "attribute-value")
            and isinstance(ident, str) and ident and aggregate == f"catalog:{kind}:{ident}"):
        return kind, ident
    raise InvalidEvent("Outbox aggregate does not match the catalog payload")


def lock_and_checkpoint(tx, event, namespace):
    # A Neo4j write lock spans the HTTP read and graph commit, across
    # processes and overlapping product, category and value aggregates.
    tx.run("""
        MERGE (n:CPKGSync {key: $key})
        SET n.lockCounter = coalesce(n.lockCounter, 0) + 1
    """, key=namespace + "/lock").consume()
    cursor = namespace + "/event/" + event["aggregateId"]
    previous = tx.run("""
        MATCH (c:CPKGSync {key: $key}) RETURN c.version AS version, c.source AS source
    """, key=cursor).single()
    if previous and previous["source"] not in (None, "catalog"):
        raise ValueError("Catalog checkpoint source mismatch")
    return cursor, previous["version"] if previous else -1


def apply_snapshot(tx, event, kind, ident, rows, version, domain, namespace, cursor):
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
        SET c.namespace = $ns, c.aggregateId = $aggregate, c.version = $version, c.source = 'catalog'
    """, key=cursor, ns=namespace, aggregate=event["aggregateId"], version=version).consume()
    return "applied"


def project_event(tx, event, read_snapshot, domain, namespace):
    kind, ident = target(event)
    cursor, previous = lock_and_checkpoint(tx, event, namespace)
    if previous >= event["aggregateVersion"]:
        return "already_applied"
    rows, version = read_snapshot(kind, ident)
    if version < event["aggregateVersion"]:
        raise ValueError("Catalog snapshot is behind the event")
    return apply_snapshot(tx, event, kind, ident, rows, version, domain, namespace, cursor)
