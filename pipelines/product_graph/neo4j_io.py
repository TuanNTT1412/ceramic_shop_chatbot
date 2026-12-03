"""Write and verify only the Product KG projection in Neo4j."""

from collections import defaultdict
from contextlib import contextmanager
from neo4j import GraphDatabase

from pipelines.database_config import neo4j_connection
from pipelines.knowledge_graph.neo4j_io import snapshot as domain_snapshot
from .projection import DOMAIN_NAMESPACE, TYPES, digest, node_key, require


RELATIONS = {"BELONGS_TO_CATEGORY", "HAS_VARIANT", "HAS_ATTRIBUTE", "BELONGS_TO_TYPE", "MAPS_TO"}
CONSTRAINT = "CREATE CONSTRAINT cpkg_node_key IF NOT EXISTS FOR (n:CPKGNode) REQUIRE n.key IS UNIQUE"


@contextmanager
def neo4j_session(no_auth=False):
    uri, auth, database = neo4j_connection(no_auth)
    with GraphDatabase.driver(uri, auth=auth, connection_timeout=5) as driver:
        with driver.session(database=database) as session:
            yield session


def verify_domain(tx, release):
    nodes, edges = domain_snapshot(tx, {"namespace": DOMAIN_NAMESPACE, "kgVersion": release.version})
    require(nodes == release.nodes and edges == release.edges, "Live Domain KG differs from its release")
    return {"nodes": len(nodes), "relationships": len(edges), "sha256": digest([nodes, edges])}


def ensure_constraint(session):
    session.run(CONSTRAINT).consume()
    rows = session.run("""
        SHOW CONSTRAINTS YIELD name, type, labelsOrTypes, properties
        WHERE name = 'cpkg_node_key' RETURN type, labelsOrTypes, properties
    """).data()
    require(rows == [{"type": "UNIQUENESS", "labelsOrTypes": ["CPKGNode"], "properties": ["key"]}],
            "Product KG uniqueness constraint mismatch")


def current_nodes(tx, namespace, keys=None):
    rows = tx.run("""
        MATCH (n:CPKGNode {namespace: $ns})
        WHERE $keys IS NULL OR n.key IN $keys
        RETURN n.key AS key, labels(n) AS labels, properties(n) AS properties
    """, ns=namespace, keys=keys)
    return {row["key"]: {"labels": sorted(row["labels"]), "properties": row["properties"]} for row in rows}


def current_edges(tx, namespace, owners=None):
    return tx.run("""
        MATCH (a:CPKGNode {namespace: $ns})-[r {namespace: $ns}]->(b)
        WHERE $owners IS NULL OR a.key IN $owners
        RETURN a.key AS src, type(r) AS rel, b.key AS dst, properties(r) AS properties
    """, ns=namespace, owners=owners).data()


def verify_projection(tx, graph, owned_keys=None):
    nodes = current_nodes(tx, graph.namespace, None if owned_keys is None else sorted(graph.nodes))
    expected = {key: {"labels": sorted(("CPKGNode", row["label"])), "properties": row["properties"]}
                for key, row in graph.nodes.items()}
    require(nodes == expected, "Neo4j Product KG node contents differ from PostgreSQL")
    edges = current_edges(tx, graph.namespace, owned_keys)
    actual = {(row["rel"], row["src"], row["dst"]) for row in edges}
    require(len(edges) == len(actual) and actual == graph.edges
            and all(row["properties"] == {"namespace": graph.namespace} for row in edges),
            "Neo4j Product KG relationship contents differ from PostgreSQL")
    return digest([expected, sorted(actual)])


def reconcile(tx, graph, *, existing_keys=None, edge_owners=None):
    stats = defaultdict(int)

    def run(query, **params):
        summary = tx.run(query, ns=graph.namespace, **params).consume().counters
        for name in ("nodes_created", "relationships_created", "nodes_deleted", "relationships_deleted", "properties_set"):
            stats[name] += getattr(summary, name)

    by_label = defaultdict(list)
    for row in graph.nodes.values():
        by_label[row["label"]].append(row["properties"])
    for label, _, _ in TYPES.values():
        if not by_label[label]:
            continue
        run(f"""
            UNWIND $rows AS props
            MERGE (n:CPKGNode:{label} {{key: props.key, namespace: $ns}})
            WITH n, props WHERE properties(n) <> props
            SET n = props
        """, rows=sorted(by_label[label], key=lambda row: row["key"]))

    existing = current_edges(tx, graph.namespace, edge_owners)
    stale = []
    for row in existing:
        if (row["rel"], row["src"], row["dst"]) not in graph.edges:
            stale.append({k: row[k] for k in ("rel", "src", "dst")})
    if stale:
        run("""
            UNWIND $rows AS row
            MATCH (a:CPKGNode {key: row.src, namespace: $ns})-[r {namespace: $ns}]->(b {key: row.dst})
            WHERE type(r) = row.rel
            DELETE r
        """, rows=stale)

    by_relation = defaultdict(list)
    for rel, src, dst in sorted(graph.edges):
        require(rel in RELATIONS, "Unknown Product KG relationship")
        by_relation[rel].append({"src": src, "dst": dst})
    for rel, rows in by_relation.items():
        endpoint = ":CDKGEntity" if rel == "MAPS_TO" else ":CPKGNode"
        run(f"""
            UNWIND $rows AS row
            MATCH (a:CPKGNode {{key: row.src, namespace: $ns}}), (b{endpoint} {{key: row.dst}})
            MERGE (a)-[:{rel} {{namespace: $ns}}]->(b)
        """, rows=rows)

    stale_keys = set(current_nodes(tx, graph.namespace, existing_keys)) - graph.nodes.keys()
    if stale_keys:
        # A foreign relationship prevents DELETE and rolls back the transaction.
        run("MATCH (n:CPKGNode {namespace: $ns}) WHERE n.key IN $keys DELETE n", keys=sorted(stale_keys))
    return dict(stats)


def import_catalog(tx, graph, domain):
    before = verify_domain(tx, domain)
    stats = reconcile(tx, graph)
    graph_hash = verify_projection(tx, graph)
    after = verify_domain(tx, domain)
    require(before == after, "Domain KG changed during Product KG import")
    return {"changes": stats, "productSha256": graph_hash, "domain": after}


def update_product(tx, catalog_graph, product_id):
    """Replace one aggregate atomically from a validated snapshot. Shared orphan cleanup is full-import only."""
    graph = catalog_graph.subset(product_id)
    root = node_key(graph.namespace, "products", product_id)
    prior = tx.run("""
        MATCH (:CPKGProduct {key: $root, namespace: $ns})-[:HAS_VARIANT {namespace: $ns}]->
              (v:CPKGProductVariant {namespace: $ns})
        RETURN v.key AS key
    """, root=root, ns=graph.namespace)
    owners = {root, *(row["key"] for row in prior)}
    owners.update(key for key, row in graph.nodes.items() if row["label"] == "CPKGProductVariant")
    edge_owners = owners | {key for key, row in graph.nodes.items() if row["label"] == "CPKGAttributeValue"}
    stats = reconcile(tx, graph, existing_keys=sorted(owners), edge_owners=sorted(edge_owners))
    require(set(current_nodes(tx, graph.namespace, sorted(owners))) == owners.intersection(graph.nodes),
            "Stale Product aggregate nodes remain")
    verify_projection(tx, graph, sorted(edge_owners))
    return stats
