"""Audit or copy the chatbot projection from Neo4j local to AuraDB."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

from pipelines.database_config import aura_connection, neo4j_connection


IDENTITIES = {"CDKGNode": "key", "CPKGNode": "key", "CPKGSync": "key",
              "KBOnlyChunk": "chunkId", "PolicyChunk": "chunkId", "VectorState": "key"}
FREE_QUOTA = (200_000, 400_000)
MANIFEST = Path(__file__).resolve().parents[1] / "artifacts/vector_index/manifest.json"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=lambda item: {"nativeType": type(item).__name__, "value": str(item)})


def quote(identifier):
    return "`" + identifier.replace("`", "``") + "`"


def snapshot(tx, *, local=False):
    nodes = {}
    ids = {}
    for row in tx.run("""
        MATCH (n) WHERE $local OR any(label IN labels(n) WHERE label IN $roots)
        RETURN elementId(n) AS handle, labels(n) AS labels, properties(n) AS props
        """, local=local, roots=list(IDENTITIES)):
        labels = sorted(row["labels"])
        roots = set(labels).intersection(IDENTITIES)
        require(len(roots) == 1, "Node has no unique supported identity label")
        root = next(iter(roots))
        value = row["props"].get(IDENTITIES[root])
        key = (root, value)
        require(isinstance(value, str) and value and key not in nodes, "Invalid or duplicate node identity")
        nodes[key] = (labels, row["props"])
        ids[row["handle"]] = key
    edges = Counter()
    edge_props = {}
    for row in tx.run("""
        MATCH (a)-[r]->(b)
        WHERE $local OR (any(label IN labels(a) WHERE label IN $roots)
                         AND any(label IN labels(b) WHERE label IN $roots))
        RETURN elementId(a) AS src, type(r) AS kind, elementId(b) AS dst, properties(r) AS props
        """, local=local, roots=list(IDENTITIES)):
        key = (ids[row["src"]], row["kind"], ids[row["dst"]], canonical(row["props"]))
        edges[key] += 1
        edge_props[key] = row["props"]
    return nodes, edges, edge_props


def digest(graph):
    nodes, edges, _ = graph
    value = ([(*key, *nodes[key]) for key in sorted(nodes)], sorted(edges.items()))
    return sha256(canonical(value).encode()).hexdigest()


def audit(graph):
    nodes, edges, edge_props = graph
    labels, relations, vectors = Counter(), Counter(), Counter()
    properties, rel_properties = defaultdict(set), defaultdict(set)
    releases = []
    for (root, identity), (node_labels, props) in nodes.items():
        labels.update(node_labels)
        for label in node_labels:
            properties[label].update(props)
        if "embedding" in props:
            vector = props["embedding"]
            require(isinstance(vector, list) and len(vector) == props.get("embeddingDimension") == 768,
                    "Embedding property does not match the 768-dimensional release")
            vectors["policy" if root == "PolicyChunk" else "domain"] += 1
        if root == "VectorState" or "CDKGRelease" in node_labels:
            allowed = ("kbVersion", "kgVersion", "release", "indexName", "embeddingModel", "modelRevision",
                       "encodingVersion", "embeddingDimension", "corpusSha256", "embeddingContentHash",
                       "pipelineVersion", "schemaVersion", "ready", "readyAt", "version")
            releases.append({"identity": identity, **{k: props[k] for k in allowed if k in props}})
    for key, count in edges.items():
        relations[key[1]] += count
        rel_properties[key[1]].update(edge_props[key])
    return {"nodes": len(nodes), "relationships": sum(edges.values()), "labels": dict(labels),
            "relationshipTypes": dict(relations), "nodeProperties": {k: sorted(v) for k, v in properties.items()},
            "relationshipProperties": {k: sorted(v) for k, v in rel_properties.items()},
            "vectors": dict(vectors), "releases": releases, "sha256": digest(graph)}


def schema(tx):
    constraints = tx.run("""SHOW CONSTRAINTS YIELD name,type,entityType,labelsOrTypes,properties,createStatement
                            RETURN *""").data()
    indexes = tx.run("""SHOW INDEXES YIELD name,type,entityType,labelsOrTypes,properties,owningConstraint,
                       state,options,createStatement RETURN *""").data()
    return constraints, indexes


def signature(row):
    kind = "UNIQUENESS" if row["type"] == "NODE_PROPERTY_UNIQUENESS" else row["type"]
    return (kind, *(canonical(row.get(key)) for key in ("entityType", "labelsOrTypes", "properties")))


def index_config(row):
    values = dict((row.get("options") or {}).get("indexConfig") or {})
    if row["type"] == "VECTOR" and "vector.quantization.type" in values:
        values["vector.quantization.enabled"] = values["vector.quantization.type"].upper() in {"SCALAR", "BINARY"}
    return values


def compatible(expected, actual):
    if signature(expected) != signature(actual):
        return False
    expected_config = index_config(expected)
    actual_config = index_config(actual)
    return all(actual_config.get(key) == value for key, value in expected_config.items())


def schema_plan(source, target):
    constraints, indexes = source
    target_constraints, target_indexes = target
    by_name = {r["name"]: r for r in [*target_indexes, *target_constraints]}
    require(all(signature(r)[0] == "UNIQUENESS" and r["entityType"] == "NODE" for r in constraints),
            "Source has a constraint outside the migration's supported schema")
    require(all(any(r["labelsOrTypes"] == [root] and r["properties"] == [field] for r in constraints)
                for root, field in IDENTITIES.items()), "Source is missing an identity constraint")
    require(all(r["type"] in ("LOOKUP", "RANGE", "VECTOR") for r in indexes),
            "Source has an index outside the migration's supported schema")
    plan = []
    for group, target_group in ((constraints, target_constraints),
                                ([r for r in indexes if not r["owningConstraint"]], target_indexes)):
        for row in group:
            existing = by_name.get(row["name"])
            matches = [r for r in target_group if signature(r) == signature(row)]
            if existing is None and row["type"] == "LOOKUP" and matches:
                existing = matches[0]
            if existing is not None:
                require(compatible(row, existing), f"Conflicting Aura schema: {row['name']}")
                continue
            require(not matches, f"Aura already has this schema under a different name: {row['name']}")
            require(bool(row["createStatement"]), f"No schema creation statement for {row['name']}")
            plan.append(row)
    for row in indexes:
        owner = row["owningConstraint"]
        if owner and any(r["name"] == owner for r in target_constraints):
            backing = [r for r in target_indexes if r["owningConstraint"] == owner]
            require(len(backing) == 1 and compatible(row, backing[0]), f"Conflicting Aura backing index: {owner}")
    return plan


def missing_data(source, target):
    src_nodes, src_edges, _ = source
    dst_nodes, dst_edges, _ = target
    require(dst_nodes.keys() <= src_nodes.keys(), "Aura contains additional nodes in the migration scope")
    require(all(canonical(row) == canonical(src_nodes[key]) for key, row in dst_nodes.items()),
            "Aura node identity collides with different labels or properties")
    require(dst_edges <= src_edges, "Aura relationships conflict with the local snapshot")
    return src_nodes.keys() - dst_nodes.keys(), src_edges - dst_edges


def copy_graph(tx, source):
    nodes, _, edge_props = source
    # Serialize concurrent imports on an existing application identity. The lock
    # writes the same key back; only a missing anchor gets initialized.
    anchor = next(key for key in sorted(nodes) if key[0] == "VectorState")
    labels, props = nodes[anchor]
    pattern = ":".join(quote(label) for label in labels)
    created_anchor = tx.run(f"""
        MERGE (n:VectorState {{key: $key}})
        ON CREATE SET n:{pattern}, n = $props
        SET n.key = $key
        """, key=anchor[1], props=props).consume().counters.nodes_created
    nodes_to_copy, edges_to_copy = missing_data(source, snapshot(tx))
    node_groups = defaultdict(list)
    for key in sorted(nodes_to_copy):
        labels, props = nodes[key]
        node_groups[tuple(labels)].append(props)
    for labels, entries in node_groups.items():
        pattern = ":".join(quote(label) for label in labels)
        for offset in range(0, len(entries), 50):
            batch = entries[offset:offset + 50]
            result = tx.run(f"UNWIND $batch AS props CREATE (n:{pattern}) SET n = props", batch=batch).consume()
            require(result.counters.nodes_created == len(batch), "Incomplete node batch")
    relationships = defaultdict(list)
    for key, count in sorted(edges_to_copy.items()):
        src, kind, dst, _ = key
        relationships[(src[0], kind, dst[0])].extend(
            {"src": src[1], "dst": dst[1], "props": edge_props[key]} for _ in range(count))
    for (src, kind, dst), rows in relationships.items():
        for offset in range(0, len(rows), 200):
            batch = rows[offset:offset + 200]
            result = tx.run(f"""
                UNWIND $batch AS row
                MATCH (a:{quote(src)} {{{quote(IDENTITIES[src])}: row.src}})
                MATCH (b:{quote(dst)} {{{quote(IDENTITIES[dst])}: row.dst}})
                CREATE (a)-[r:{quote(kind)}]->(b) SET r = row.props
                """, batch=batch).consume()
            require(result.counters.relationships_created == len(batch), "Incomplete relationship batch")
    require(digest(source) == digest(snapshot(tx)), "Verification failed before commit")
    return len(nodes_to_copy) + created_anchor, sum(edges_to_copy.values())


def quota(tx, additions, rel_additions):
    counts = (tx.run("MATCH (n) RETURN count(n) AS total").single(strict=True)["total"],
              tx.run("MATCH ()-[r]->() RETURN count(r) AS total").single(strict=True)["total"])
    require(all(current + extra <= limit for current, extra, limit in zip(counts, (additions, rel_additions), FREE_QUOTA)),
            "Destination plus missing data exceeds AuraDB Free graph limits")


def check_release(info):
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    domain, policy = manifest["domain"], manifest["policy"]
    require(info["vectors"] == {"domain": domain["chunks"], "policy": policy["chunks"]},
            "Vector counts differ from the release manifest")
    match = next((r for r in info["releases"] if r.get("indexName") == domain["indexName"]
                  and r.get("release") == domain["release"]), {})
    fields = ("kbVersion", "kgVersion", "embeddingModel", "embeddingDimension", "embeddingContentHash", "encodingVersion")
    require(match.get("ready") and all(match.get(key) == domain[key] for key in fields),
            "Live domain vector state differs from the release manifest")


def await_schema(session, expected, seconds=180):
    deadline = time.monotonic() + seconds
    while True:
        current = session.execute_read(schema)
        require(not schema_plan(expected, current), "Destination schema is incomplete")
        indexes = current[1]
        required = [next(r for r in indexes if (
            r["owningConstraint"] == row["owningConstraint"] if row["owningConstraint"] else
            r["name"] == row["name"] or row["type"] == "LOOKUP" and signature(row) == signature(r)
        )) for row in expected[1]]
        require(not any(r["state"] == "FAILED" for r in required), "A required Aura index is FAILED")
        if all(r["state"] == "ONLINE" for r in required):
            return
        require(time.monotonic() < deadline, "Timed out waiting for Aura indexes to become ONLINE")
        time.sleep(2)


def verify_vector_queries(session, source, indexes):
    for index in indexes:
        if index["type"] != "VECTOR":
            continue
        label = index["labelsOrTypes"][0]
        vector = next(props["embedding"] for labels, props in source[0].values() if label in labels and "embedding" in props)
        row = session.run("""
            CALL db.index.vector.queryNodes($index, 1, $vector) YIELD node
            RETURN count(node) AS hits
            """, index=index["name"], vector=vector).single(strict=True)
        require(row["hits"] == 1, f"Vector query failed for {index['name']}")


def ddl(row, *, explain=False):
    # Cypher 5 preserves the vector-2.0 options from Neo4j 5.26.
    prefix = "CYPHER 5 " if row["type"] == "VECTOR" else ""
    return prefix + ("EXPLAIN " if explain else "") + row["createStatement"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("audit", "preflight", "apply", "verify"))
    parser.add_argument("--worker-paused", action="store_true",
                        help="Confirm the worker and other writers are stopped on source and target")
    args = parser.parse_args()
    if args.mode == "apply" and not args.worker_paused:
        parser.error("apply requires --worker-paused")
    uri, auth, database = neo4j_connection(target="local")
    require(urlsplit(uri).hostname in ("localhost", "127.0.0.1", "::1"), "Source must be local")
    with GraphDatabase.driver(uri, auth=auth) as local, local.session(database=database) as source:
        graph = source.execute_read(snapshot, local=True)
        info = audit(graph)
        expected = source.execute_read(schema)
        print(canonical({"source": info, "constraints": expected[0], "indexes": expected[1]}))
        check_release(info)
        require(all(r["state"] == "ONLINE" for r in expected[1]), "Source index is not ONLINE")
        if args.mode == "audit":
            return
        remote_uri, remote_auth, remote_db = aura_connection()
        with GraphDatabase.driver(remote_uri, auth=remote_auth) as driver, driver.session(database=remote_db) as target:
            remote = target.execute_read(snapshot)
            nodes, edges = missing_data(graph, remote)
            target.execute_read(quota, len(nodes), sum(edges.values()))
            plan = schema_plan(expected, target.execute_read(schema))
            for row in plan:
                target.run(ddl(row, explain=True)).consume()
            print(canonical({"missingNodes": len(nodes), "missingRelationships": sum(edges.values()),
                             "schemaToCreate": [r["name"] for r in plan]}))
            if args.mode == "preflight":
                return
            if args.mode == "apply":
                for row in plan:
                    target.run(ddl(row)).consume()
                await_schema(target, expected)
                created = target.execute_write(copy_graph, graph)
                print(canonical({"createdNodes": created[0], "createdRelationships": created[1]}))
            await_schema(target, expected)
            final = target.execute_read(snapshot)
            require(digest(graph) == digest(final), "Aura data differs from local snapshot")
            require(digest(graph) == digest(source.execute_read(snapshot, local=True)), "Local graph changed during verification")
            verify_vector_queries(target, graph, expected[1])
            print(canonical({"verified": True, "sha256": digest(final), "vectorIndexes": "ONLINE"}))


if __name__ == "__main__":
    try:
        main()
    except (DriverError, Neo4jError) as exc:
        print(f"Migration failed: {type(exc).__name__} ({getattr(exc, 'code', None)})", file=sys.stderr)
        sys.exit(1)
    except (ValueError, OSError) as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        sys.exit(1)
