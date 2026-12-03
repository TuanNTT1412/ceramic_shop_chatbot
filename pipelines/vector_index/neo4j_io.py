"""Index contracts and storage shared by ingestion and retrieval."""

import os
import re

from app.embedding import EmbeddingReleaseError, METADATA, VECTOR, valid_vector

STATE_CONSTRAINT = "CREATE CONSTRAINT vector_state_key IF NOT EXISTS FOR (n:VectorState) REQUIRE n.key IS UNIQUE"
POLICY_CONSTRAINT = "CREATE CONSTRAINT policy_chunk_id IF NOT EXISTS FOR (n:PolicyChunk) REQUIRE n.chunkId IS UNIQUE"
KB_CONSTRAINT = "CREATE CONSTRAINT kb_only_chunk_id IF NOT EXISTS FOR (n:KBOnlyChunk) REQUIRE n.chunkId IS UNIQUE"
DOMAIN_LABEL = "DomainVectorChunk"
DOMAIN_PROPERTIES = [VECTOR, *METADATA, "embeddingRelease"]
DEFAULT_POLICY_INDEX = "policy_chunk_embedding_idx"
STATE_KEY = "domain-chunk-embedding"


def specs():
    domain = os.environ.get("DOMAIN_VECTOR_INDEX_NAME", "domain_chunk_embedding_idx")
    policy = os.environ.get("POLICY_VECTOR_INDEX_NAME", DEFAULT_POLICY_INDEX)
    if domain == policy or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in (domain, policy)):
        raise ValueError("Invalid vector index names")
    return (domain, DOMAIN_LABEL), (policy, "PolicyChunk")


def index_record(tx, spec):
    name, label = spec
    row = tx.run("""
        SHOW VECTOR INDEXES YIELD name, entityType, labelsOrTypes, properties, options, state
        WHERE name = $name RETURN entityType, labelsOrTypes, properties, options, state
    """, name=name).single()
    if row is not None:
        options = row["options"]["indexConfig"]
        if (row["entityType"] != "NODE" or row["labelsOrTypes"] != [label] or row["properties"] != [VECTOR]
                or str(options.get("vector.similarity_function")).lower() != "cosine"):
            raise EmbeddingReleaseError("Unexpected vector index schema: " + name)
    return row


def index_ready(tx, spec, dimension):
    row = index_record(tx, spec)
    if row is None:
        return False
    if row["options"]["indexConfig"].get("vector.dimensions") != dimension:
        raise EmbeddingReleaseError(f"Vector index {spec[0]} does not accept {dimension} dimensions")
    return row["state"] == "ONLINE"


def ensure_indexes(session, dimension, *, replace_incompatible=False):
    session.run(STATE_CONSTRAINT).consume()
    session.run(POLICY_CONSTRAINT).consume()
    session.run(KB_CONSTRAINT).consume()
    for name, label in specs():
        row = index_record(session, (name, label))
        if row is not None and row["options"]["indexConfig"].get("vector.dimensions") != dimension:
            if not replace_incompatible:
                raise EmbeddingReleaseError(f"Index {name} needs an explicit model switch")
            session.run(f"DROP INDEX {name}").consume()
        session.run(f"""
            CREATE VECTOR INDEX {name} IF NOT EXISTS FOR (n:{label}) ON (n.{VECTOR})
            OPTIONS $options
        """, options={"indexConfig": {"vector.dimensions": dimension,
                                       "vector.similarity_function": "cosine"}}).consume()
        session.run("CALL db.awaitIndex($name, 120)", name=name).consume()
        if not index_ready(session, (name, label), dimension):
            raise EmbeddingReleaseError("Vector index is not online: " + name)


def lock_state(tx, key):
    return tx.run("""
        MERGE (s:VectorState {key: $key})
        SET s.lockCounter = coalesce(s.lockCounter, 0) + 1
        RETURN properties(s) AS state
    """, key=key).single(strict=True)["state"]


def reusable(stored, expected):
    return (stored is not None and all(stored.get(key) == value for key, value in expected.items())
            and bool(stored.get("embeddedAt")) and valid_vector(stored.get(VECTOR), expected["embeddingDimension"]))


def write_vectors(tx, label, rows):
    if label not in (DOMAIN_LABEL, "PolicyChunk"):
        raise ValueError("Unsupported vector node label")
    return tx.run(f"""
        UNWIND $rows AS row
        MATCH (n:{label}) WHERE elementId(n) = row.elementId
        SET n += row.properties, n.embeddedAt = coalesce(row.embeddedAt, datetime())
        WITH n, row
        CALL db.create.setNodeVectorProperty(n, $property, row.vector)
        RETURN count(n) AS count
    """, rows=rows, property=VECTOR).single(strict=True)["count"]


def neighbors(tx, name, vector, count, *, token=None):
    guard = """
        MATCH (s:VectorState {key:$key, ready:true, token:$token})
        WITH s
    """ if token is not None else ""
    return tx.run(guard + """
        CALL db.index.vector.queryNodes($name, $count, $vector) YIELD node, score
        RETURN properties(node) AS properties, score ORDER BY score DESC, node.chunkId
    """, name=name, vector=vector, count=count, key=STATE_KEY, token=token).data()
