"""Generate Cypher, import with MERGE, and verify retrieval on Neo4j."""

from collections import defaultdict
import json

from pipelines.chunking.corpus import require
from pipelines.database_config import neo4j_connection
from pipelines.knowledge_graph.graph import EDGE_TYPES, NAMESPACE
from pipelines.vector_index.neo4j_io import DOMAIN_LABEL, DOMAIN_PROPERTIES


CONSTRAINT = "CREATE CONSTRAINT cdkg_node_key IF NOT EXISTS FOR (n:CDKGNode) REQUIRE n.key IS UNIQUE"
VERSION_FILTER = "e.namespace = $namespace AND e.kgVersion = $kgVersion"
EVIDENCE_RETURN = """
RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit
"""
EVIDENCE_MATCH = """
MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)
"""


def retrieval(where):
    return f"""
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE {VERSION_FILTER} AND ({where})
{EVIDENCE_MATCH}
{EVIDENCE_RETURN}
""".strip()


QUERY_CASES = {
    "ceramic_type": (retrieval("e.entityId = $entity"), {"entity": "CeramicType:bone-china", "limit": 6}),
    "glaze_care": (retrieval("e.entityId = $entity AND claim.predicate = 'HAS_CARE_INSTRUCTION'"),
                   {"entity": "Glaze:glaze", "limit": 6}),
    "style": (retrieval("(obj.entityId = $entity OR e.entityId = $entity) AND claim.claimType = 'recommendation'"),
              {"entity": "Style:modern", "limit": 10}),
    "selection": (retrieval("e.entityId = $entity AND claim.predicate = 'HAS_SELECTION_CRITERION'"),
                  {"entity": "Usage:cup-selection", "limit": 6}),
    "five_elements": (
        retrieval("e.entityId = $entity AND claim.predicate IN ['GENERATES','CONTROLS','HAS_COLOR_CORRESPONDENCE']"),
        {"entity": "Element:wood", "limit": 18},
    ),
    "trace_evidence": (retrieval("e.entityId = $entity"), {"entity": "CeramicType:stoneware", "limit": 8}),
    "multisource": (retrieval("size(claim.evidenceSourceIds) > 1"), {"limit": 12}),
    "nap_am_chain": ("""
MATCH (e:CDKGCanChi)<-[:SUBJECT]-(first:CDKGClaim)-[:OBJECT]->(nap:CDKGNapAm)
      <-[:SUBJECT]-(second:CDKGClaim)-[:OBJECT]->(element:CDKGElement)
WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND e.entityId = $entity
  AND first.predicate = 'HAS_NAP_AM' AND second.predicate = 'HAS_ELEMENT'
UNWIND [first, second] AS claim
MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)
RETURN e.entityId AS entity, nap.entityId AS napAm, element.entityId AS element,
       claim.predicate AS relation, claim.claimId AS claimId, claim.statement AS statement,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       claim.scope AS scope, chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, chunk.chunkId LIMIT $limit
""".strip(), {"entity": "CanChi:giap-ty", "limit": 12}),
}


def group_nodes(nodes):
    groups = defaultdict(list)
    for node in nodes:
        groups[tuple(node["labels"])].append(node)
    return sorted(groups.items())


def group_edges(edges):
    groups = defaultdict(list)
    for edge in edges:
        groups[edge["type"]].append(edge)
    return sorted(groups.items())


def node_query(labels, rows="$rows"):
    attached = ":".join(labels[1:])
    return (f"UNWIND {rows} AS row MERGE (n:CDKGNode {{key: row.key, "
            "namespace: row.properties.namespace, kgVersion: row.properties.kgVersion}) "
            f"SET n:{attached} SET n += row.properties")


def edge_query(rel, rows="$rows"):
    require(rel in EDGE_TYPES, f"Unknown edge type: {rel}")
    return (f"UNWIND {rows} AS row "
            "MATCH (a:CDKGNode {key: row.from}), (b:CDKGNode {key: row.to}) "
            f"MERGE (a)-[r:{rel} {{key: row.key}}]->(b) SET r += row.properties")


def batch(items, size=50):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def literal(value):
    if isinstance(value, dict):
        return "{" + ",".join(f"\x60{k}\x60:{literal(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(literal(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def import_queries(nodes, edges, inline=False):
    for labels, group in group_nodes(nodes):
        for rows in batch(group):
            yield (node_query(labels, literal(rows)), {}) if inline else (node_query(labels), {"rows": rows})
    for rel, group in group_edges(edges):
        for rows in batch(group):
            yield (edge_query(rel, literal(rows)), {}) if inline else (edge_query(rel), {"rows": rows})


def cypher_export(nodes, edges):
    commands = [CONSTRAINT, *(query for query, _ in import_queries(nodes, edges, inline=True))]
    return (";\n\n".join(commands) + ";\n").encode("utf-8")


def browser_export(kg):
    lines = [f":param kgVersion => {literal(kg)}", f":param namespace => {literal(NAMESPACE)}", ""]
    lines.extend([
        "// Tổng thể, giới hạn trực quan 120 dòng.",
        "MATCH p=(e:CDKGEntity)<-[:SUBJECT]-(c:CDKGClaim)-[:SUPPORTED_BY]->(:CDKGChunk)<-[:HAS_CHUNK]-(:CDKGSource)",
        f"WHERE {VERSION_FILTER} RETURN p LIMIT 120;", "",
        "// Đổi $topic giữa K01 và K05.",
        ':param topic => "K01"',
        "MATCH p=(e:CDKGEntity)<-[:SUBJECT]-(c:CDKGClaim)-[:SUPPORTED_BY]->(chunk:CDKGChunk)",
        f"WHERE {VERSION_FILTER} AND $topic IN chunk.topics RETURN p LIMIT 80;", "",
    ])
    for name, (query, params) in QUERY_CASES.items():
        lines.append(f"// {name}")
        lines.extend(f":param {k} => {literal(v)}" for k, v in params.items())
        lines.extend([query + ";", ""])
    return "\n".join(lines).encode("utf-8")


def snapshot(session, params):
    nodes = session.run("""
        MATCH (n:CDKGNode {namespace: $namespace, kgVersion: $kgVersion})
        RETURN n.key AS key, labels(n) AS labels, properties(n) AS properties ORDER BY key
    """, **params).data()
    edges = session.run("""
        MATCH (a:CDKGNode)-[r {namespace: $namespace, kgVersion: $kgVersion}]->(b:CDKGNode)
        RETURN r.key AS key, type(r) AS type, a.key AS from, b.key AS to, properties(r) AS properties ORDER BY key
    """, **params).data()
    for n in nodes:
        n["labels"].sort()
        if "CDKGChunk" in n["labels"]:
            for key in DOMAIN_PROPERTIES:
                n["properties"].pop(key, None)
            n["labels"] = [label for label in n["labels"] if label != DOMAIN_LABEL]
    return nodes, edges


def other_counts(session, params):
    nodes = session.run("""
        MATCH (n) WHERE coalesce(n.namespace, '') <> $namespace OR coalesce(n.kgVersion, '') <> $kgVersion
        RETURN count(n) AS count
    """, **params).single(strict=True)["count"]
    edges = session.run("""
        MATCH ()-[r]->() WHERE coalesce(r.namespace, '') <> $namespace OR coalesce(r.kgVersion, '') <> $kgVersion
        RETURN count(r) AS count
    """, **params).single(strict=True)["count"]
    return {"nodes": nodes, "relationships": edges}


def write_graph(tx, nodes, edges, inline):
    counters = {"nodesCreated": 0, "relationshipsCreated": 0}
    for query, params in import_queries(nodes, edges, inline=inline):
        summary = tx.run(query, **params).consume()
        counters["nodesCreated"] += summary.counters.nodes_created
        counters["relationshipsCreated"] += summary.counters.relationships_created
    return counters


def run_queries(session, session_params):
    results = {}
    for name, (query, params) in QUERY_CASES.items():
        data = session.run(query, **session_params, **params).data()
        require(data and all(row["chunkId"] and row["sourceId"] and row["conditions"] is not None
                             and row["locators"] for row in data),
                f"Retrieval case missing evidence: {name}")
        for row in data:
            row["locators"] = [{k: loc[k] for k in ("pdfPage", "printedPage", "blockIndex", "elementIndex")
                                if k in loc} for loc in json.loads(row["locators"])]
        results[name] = {"rowCount": len(data), "rows": data}
    require({r["relation"] for r in results["nap_am_chain"]["rows"]} == {"HAS_NAP_AM", "HAS_ELEMENT"},
            "Incomplete Can Chi traversal")
    require({r["sourceId"] for r in results["five_elements"]["rows"]} == {"PT01", "PT02", "PT03"},
            "Five Elements traversal missed one palette")
    require(len({r["sourceId"] for r in results["multisource"]["rows"]}) >= 2,
            "Multi-source traversal did not return independent sources")
    return results


def import_checked(tx, nodes, edges, inline, expected, params):
    counters = write_graph(tx, nodes, edges, inline)
    require(snapshot(tx, params) == expected, "Neo4j snapshot differs from JSON export")
    return counters, run_queries(tx, params)


def import_and_verify(kg, nodes, edges, *, inline_check=False, no_auth=False):
    from neo4j import GraphDatabase

    uri, auth, database = neo4j_connection(no_auth)
    expected = ([{**n, "labels": sorted(n["labels"])} for n in nodes], edges)
    params = {"namespace": NAMESPACE, "kgVersion": kg}
    with GraphDatabase.driver(uri, auth=auth, connection_timeout=5) as driver:
        with driver.session(database=database) as session:
            before = other_counts(session, params)
            session.run(CONSTRAINT).consume()
            session.run("CALL db.awaitIndexes(60)").consume()
            constraints = session.run("SHOW CONSTRAINTS YIELD name, labelsOrTypes, properties "
                                      "WHERE name = 'cdkg_node_key' RETURN labelsOrTypes, properties").data()
            require(constraints == [{"labelsOrTypes": ["CDKGNode"], "properties": ["key"]}], "Namespace constraint mismatch")
            first, results = session.execute_write(import_checked, nodes, edges, inline_check, expected, params)
            second = session.execute_write(write_graph, nodes, edges, False)
            require(second == {"nodesCreated": 0, "relationshipsCreated": 0}
                    and snapshot(session, params) == expected, "Neo4j repeat import changed graph")
            after = other_counts(session, params)
            require(after == before, "Non-target graph counts changed during import")
            version = session.run("CALL dbms.components() YIELD versions RETURN versions").single(strict=True)["versions"][0]
    return {
        "status": "passed", "kgVersion": kg, "engineVersion": version, "database": database,
        "namespace": NAMESPACE, "firstImport": first, "secondImport": second,
        "firstImportMethod": "inline_exported_cypher" if inline_check else "parameterized_json",
        "secondImportMethod": "parameterized_json",
        "nodes": len(nodes), "relationships": len(edges), "exactNodeAndEdgeProperties": True,
        "inlineCypherVerified": inline_check, "otherGraphBefore": before, "otherGraphAfter": after,
    }, {"status": "passed", "kgVersion": kg, "queryCount": len(results), "queries": results}
