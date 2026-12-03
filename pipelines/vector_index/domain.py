"""Publish a consistent vector overlay on the immutable Domain KG release."""

from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

from app.embedding import EmbeddingReleaseError, VECTOR
from app.embedding_text import embedding_text
from pipelines.product_graph.neo4j_io import verify_domain
from pipelines.product_graph.projection import DOMAIN_NAMESPACE, digest, load_domain, require
from pipelines.product_graph.run import DOMAIN_VERSION

from .neo4j_io import (DEFAULT_POLICY_INDEX, DOMAIN_LABEL, DOMAIN_PROPERTIES, STATE_KEY, index_ready,
                       lock_state, neighbors, reusable, specs, write_vectors)

RELEASES = Path(__file__).resolve().parents[2] / "data/releases"
MANIFEST = RELEASES.parents[1] / "artifacts/vector_index/manifest.json"


@lru_cache(maxsize=4)
def load_release(kg_version):
    kg = load_domain(RELEASES, kg_version)
    kg_manifest = json.loads((RELEASES / kg_version / "manifest.json").read_bytes())
    kb_version = kg_manifest["kbVersion"]
    kb_dir = RELEASES / kb_version
    manifest = (kb_dir / "manifest.json").read_bytes()
    require(sha256(manifest).hexdigest() == kg_manifest["inputs"]["kbManifestSha256"], "KB manifest checksum mismatch")
    kb_manifest = json.loads(manifest)
    raw = (kb_dir / "chunks.jsonl").read_bytes()
    checksum = sha256(raw).hexdigest()
    require(kb_manifest["kbVersion"] == kb_version and kb_manifest["status"] == "passed"
            and checksum == kb_manifest["files"]["chunks.jsonl"], "KB corpus checksum mismatch")
    chunks = {r["chunkId"]: r for r in map(json.loads, raw.splitlines())}
    nodes = {r["properties"]["chunkId"]: r["properties"] for r in kg.nodes if "CDKGChunk" in r["labels"]}
    require(len(chunks) == len(raw.splitlines()) and nodes.keys() <= chunks.keys()
            and all(chunks[k]["contentSha256"] == n["contentSha256"] and
                    embedding_text(chunks[k]) == embedding_text(n) for k, n in nodes.items()),
            "KB and Domain KG Chunk nodes differ")
    return kg, kb_version, checksum, chunks


def current_release():
    return load_release(os.environ.get("CPKG_DOMAIN_VERSION", DOMAIN_VERSION))


def domain_contract(release, profile):
    kg, kb_version, checksum, _ = release
    return {"kbVersion": kb_version, "kgVersion": kg.version, "corpusSha256": checksum,
            "indexName": specs()[0][0], **profile.metadata(checksum)}


def expected_chunks(release, profile):
    contract = domain_contract(release, profile)
    generation = "embedding-v1-" + digest(contract)[:20]
    _, _, _, chunks = release
    desired = {key: {**profile.metadata(sha256(embedding_text(row).encode()).hexdigest()),
                     "embeddingRelease": generation} for key, row in chunks.items()}
    return generation, contract, desired


def domain_state(tx):
    row = tx.run("MATCH (n:VectorState {key:$key}) RETURN properties(n) AS state", key=STATE_KEY).single()
    return row["state"] if row else {}


def require_active(state, profile):
    targets = specs()
    if any(state.get(k) != v for k, v in profile.metadata().items()):
        current = state.get("embeddingModel", "none")
        raise EmbeddingReleaseError(
            f"Embedding configuration {profile.model} ({profile.revision}, {profile.dimension}, {profile.dtype}) "
            f"does not match the active release ({current}, {state.get('modelRevision', 'none')}, "
            f"{state.get('embeddingDimension', 'none')}, {state.get('encodingVersion', 'none')})")
    if not state.get("ready") or not state.get("release") or not state.get("token"):
        raise EmbeddingReleaseError("Embedding release is not ready")
    if (state.get("indexName") != targets[0][0]
            or state.get("policyIndexName", DEFAULT_POLICY_INDEX) != targets[1][0]):
        raise EmbeddingReleaseError("Configured indexes do not match the active embedding release")
    return state["token"]


def begin_build(tx, generation, contract, profile, *, switch, domain_only):
    state = lock_state(tx, STATE_KEY)
    policy_index = specs()[1][0]
    if state.get("release"):
        same_profile = all(state.get(k) == v for k, v in profile.metadata().items())
        if (not same_profile or state.get("switching")) and not switch:
            raise EmbeddingReleaseError("Use --switch-model to replace or finish replacing the active embedding model")
        if (state.get("indexName") != contract["indexName"]
                or state.get("policyIndexName", DEFAULT_POLICY_INDEX) != policy_index):
            raise EmbeddingReleaseError("Keep the configured index names when rebuilding a vector release")
    if domain_only:
        require_active(state, profile)
        if state["release"] != generation:
            raise EmbeddingReleaseError("A new embedding release requires a full build")
    token = str(uuid4())
    tx.run("""
        MATCH (s:VectorState {key:$key})
        SET s.readyAt=CASE WHEN s.release=$release THEN s.readyAt ELSE null END
        SET s += $contract, s.release=$release, s.token=$token, s.ready=false,
            s.policyIndexName=$policy, s.switching=$switch
    """, key=STATE_KEY, contract=contract, release=generation, token=token,
           policy=policy_index, switch=switch).consume()
    return token


def require_build(state, token):
    if state.get("token") != token or state.get("ready") is not False:
        raise EmbeddingReleaseError("Another build superseded this embedding release")


def stored_chunks(tx, version):
    return {r["chunkId"]: (r["elementId"], r["props"]) for r in tx.run("""
        MATCH (n {kgVersion:$version})
        WHERE (n:CDKGChunk AND n.namespace=$namespace) OR n:KBOnlyChunk
        RETURN n.chunkId AS chunkId, elementId(n) AS elementId, properties(n) AS props
    """, namespace=DOMAIN_NAMESPACE, version=version)}


def previous_vectors(tx, keys):
    return tx.run("""
        MATCH (n:DomainVectorChunk)
        WHERE n.chunkId IN $keys AND n.embedding IS NOT NULL
          AND (n:KBOnlyChunk OR (n:CDKGChunk AND n.namespace=$namespace))
        RETURN n.chunkId AS chunkId, properties(n) AS props
        ORDER BY n.kgVersion, n.chunkId
    """, keys=keys, namespace=DOMAIN_NAMESPACE).data()


def prepare_nodes(tx, release):
    kg, kb_version, _, chunks = release
    originals = [r["properties"]["chunkId"] for r in kg.nodes if "CDKGChunk" in r["labels"]]
    supplemental = sorted(chunks.keys() - set(originals))
    retired = tx.run("""
        MATCH (n:KBOnlyChunk) WHERE NOT n.chunkId IN $ids
        DELETE n RETURN count(*) AS count
    """, ids=supplemental).single(strict=True)["count"]
    tx.run("""
        UNWIND $rows AS row
        MERGE (n:KBOnlyChunk {chunkId:row.chunkId})
        SET n:DomainVectorChunk, n += row
    """, rows=[{"chunkId": key, "kgVersion": kg.version, "kbVersion": kb_version,
                 "sourceId": chunks[key]["sourceId"]} for key in supplemental]).consume()
    tx.run("""
        MATCH (n:CDKGChunk {namespace:$namespace, kgVersion:$version})
        SET n:DomainVectorChunk
    """, namespace=DOMAIN_NAMESPACE, version=kg.version).consume()
    return len(originals), retired


def stage(tx, release, desired, computed, profile, token):
    state = lock_state(tx, STATE_KEY)
    require_build(state, token)
    kg = release[0]
    integrity = verify_domain(tx, kg)
    original_count, retired = prepare_nodes(tx, release)
    stored = stored_chunks(tx, kg.version)
    require(stored.keys() == desired.keys(), "Live Domain KG Chunk IDs differ from release")
    changed = []
    for key, expected in desired.items():
        ident, previous = stored[key]
        if reusable(previous, expected):
            continue
        # A different release marker alone does not invalidate an otherwise identical vector.
        origin = previous if reusable(previous, profile.metadata(expected["embeddingContentHash"])) else computed.get(key)
        require(origin is not None, "Domain vectors changed concurrently. Repeat the build.")
        changed.append({"elementId": ident, "properties": expected, "vector": origin[VECTOR],
                        "embeddedAt": origin.get("embeddedAt")})
    require(not tx.run("""
        MATCH (n:DomainVectorChunk)
        WHERE n.embedding IS NOT NULL AND NOT (n:KBOnlyChunk OR (n:CDKGChunk AND n.namespace=$namespace))
        RETURN n LIMIT 1
    """, namespace=DOMAIN_NAMESPACE).peek(), "Domain index contains a foreign embedding overlay")
    obsolete = tx.run("""
        MATCH (n:CDKGChunk {namespace:$namespace})
        WHERE n.kgVersion <> $version AND n:DomainVectorChunk
        FOREACH (key IN $props | SET n[key] = null)
        REMOVE n:DomainVectorChunk
        RETURN count(n) AS count
    """, namespace=DOMAIN_NAMESPACE, version=kg.version, props=DOMAIN_PROPERTIES).single(strict=True)["count"]
    if changed:
        require(write_vectors(tx, DOMAIN_LABEL, changed) == len(changed), "Incomplete Domain vector write")
    return integrity, len(changed), obsolete + retired, original_count


def verify_index(tx, release, generation, desired, dimension):
    require(index_ready(tx, specs()[0], dimension), "Domain vector index is unavailable")
    stored = stored_chunks(tx, release[0].version)
    require(stored.keys() == desired.keys() and all(reusable(stored[k][1], props) for k, props in desired.items()),
            "Domain vector coverage or metadata mismatch")
    first = next(iter(stored.values()))[1]
    rows = neighbors(tx, specs()[0][0], first[VECTOR], len(desired))
    require(len(rows) == len(desired) and {r["properties"]["chunkId"] for r in rows} == desired.keys()
            and all(r["properties"]["embeddingRelease"] == generation for r in rows),
            "Domain vector index does not cover the complete release")
    return verify_domain(tx, release[0])


def publish(tx, token, dimension):
    state = lock_state(tx, STATE_KEY)
    require_build(state, token)
    if not all(index_ready(tx, spec, dimension) for spec in specs()):
        raise EmbeddingReleaseError("Both vector indexes must be online before publishing")
    result = tx.run("""
        MATCH (s:VectorState {key:$key})
        SET s.ready=true, s.readyAt=coalesce(s.readyAt, datetime()), s.switching=false
        RETURN toString(s.readyAt) AS readyAt
    """, key=STATE_KEY).single(strict=True)
    return result["readyAt"]


def build_domain(session, encoder, release, token):
    profile = encoder.profile
    generation, contract, desired = expected_chunks(release, profile)
    integrity = session.execute_read(verify_domain, release[0])
    stored = session.execute_read(stored_chunks, release[0].version)
    missing = {key: profile.metadata(expected["embeddingContentHash"]) for key, expected in desired.items()
               if not reusable(stored.get(key, (None, None))[1], profile.metadata(expected["embeddingContentHash"]))}
    reusable_vectors = {}
    if missing:
        for row in session.execute_read(previous_vectors, list(missing)):
            key, props = row["chunkId"], row["props"]
            if reusable(props, missing[key]):
                reusable_vectors[key] = props
    needed = sorted(missing.keys() - reusable_vectors.keys())
    vectors = encoder.embed_documents(embedding_text(release[3][key]) for key in needed) if needed else []
    reused_or_encoded = {**reusable_vectors, **{k: {VECTOR: v} for k, v in zip(needed, vectors, strict=True)}}
    before, writes, removed, original_count = session.execute_write(
        stage, release, desired, reused_or_encoded, profile, token)
    after = session.execute_read(verify_index, release, generation, desired, profile.dimension)
    require(integrity == before == after, "The underlying Domain KG changed during vector ingestion")
    return {**contract, "indexState": "ONLINE", "release": generation,
            "chunks": len(desired), "encoded": len(needed),
            "written": writes, "obsoleteRemoved": removed, "domainGraph": after,
            "existingDomainNodes": original_count, "kbOnlyNodes": len(desired) - original_count}
