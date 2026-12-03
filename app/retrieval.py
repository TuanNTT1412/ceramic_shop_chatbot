"""Runtime retrieval with release gating and an authoritative policy fallback."""

import json
from neo4j.exceptions import DriverError, Neo4jError

from app.embedding import EmbeddingReleaseError, get_encoder
from pipelines.product_graph.catalog import postgres
from pipelines.product_graph.neo4j_io import neo4j_session
from pipelines.vector_index.domain import MANIFEST, current_release, domain_state, expected_chunks, require_active
from pipelines.vector_index.neo4j_io import index_ready, neighbors, reusable, specs
from pipelines.vector_index.policy import chunk_rows, published, stored_policy_chunks


def check_limit(top_k):
    if type(top_k) is not int or not 1 <= top_k <= 100:
        raise ValueError("top_k must be an integer between 1 and 100")


def domain_hits(tx, encoder, query, top_k, generation, contract, desired):
    state = domain_state(tx)
    token = require_active(state, encoder.profile)
    if (state.get("release") != generation or any(state.get(k) != v for k, v in contract.items())
            or not index_ready(tx, specs()[0], encoder.profile.dimension)):
        raise EmbeddingReleaseError("Domain vector index does not match the current KB release")
    vector = encoder.embed_query(query)
    rows = neighbors(tx, contract["indexName"], vector, min(top_k, len(desired)), token=token)
    for row in rows:
        prop = row["properties"]
        expected = desired.get(prop.get("chunkId"))
        if expected is None or not reusable(prop, expected):
            raise EmbeddingReleaseError("Domain vector result does not belong to the current release")
    if require_active(domain_state(tx), encoder.profile) != token:
        raise EmbeddingReleaseError("Domain vector release changed during retrieval")
    return rows


def search_domain_chunks(query, top_k=5):
    check_limit(top_k)
    encoder = get_encoder()
    release = current_release()
    generation, contract, desired = expected_chunks(release, encoder.profile)
    with neo4j_session() as session:
        hits = session.execute_read(domain_hits, encoder, query, top_k, generation, contract, desired)
    kg, kb_version, _, chunks = release
    sources = {n["properties"]["sourceId"]: n["properties"] for n in kg.nodes if "CDKGSource" in n["labels"]}
    results = []
    for number, hit in enumerate(hits, 1):
        chunk = chunks[hit["properties"]["chunkId"]]
        source = sources[chunk["sourceId"]]
        results.append({
            "rank": number, "score": hit["score"], "chunkId": chunk["chunkId"], "text": chunk["text"],
            "headingPath": chunk["headingPath"], "contextText": chunk["contextText"],
            "source": {key: source[key] for key in ("sourceId", "title", "rawPath", "sourceUrl") if key in source},
            "locator": chunk["segments"], "contextLocator": chunk["contextSegments"],
            "kbVersion": kb_version, "kgVersion": kg.version,
        })
    return results


def policy_hits(tx, profile, token, vector, top_k, desired):
    spec = specs()[1]
    if require_active(domain_state(tx), profile) != token:
        raise EmbeddingReleaseError("Policy vector release changed during retrieval")
    if not index_ready(tx, spec, profile.dimension):
        return None
    stored = stored_policy_chunks(tx)
    if (stored.keys() != desired.keys()
            or any(not reusable(stored[k], props) for k, (props, _) in desired.items())):
        return None
    hits = neighbors(tx, spec[0], vector, min(top_k, len(desired)), token=token)
    if len(hits) != min(top_k, len(desired)):
        return None
    for hit in hits:
        props = hit["properties"]
        key = props.get("chunkId")
        if key not in desired or not reusable(props, desired[key][0]):
            return None
    return [(hit["properties"]["chunkId"], hit["score"]) for hit in hits]


def current_policies():
    with postgres() as conn:
        return published(conn)


def policy_release(profile):
    try:
        with neo4j_session() as session:
            return require_active(session.execute_read(domain_state), profile)
    except (Neo4jError, DriverError):
        # An offline graph permits PostgreSQL-only search for the last verified deployment.
        try:
            manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
            domain, policy = manifest["domain"], manifest["policy"]
            state = {**domain, "ready": manifest["status"] == "ready",
                     "policyIndexName": policy["indexName"], "token": "offline:" + domain["release"]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise EmbeddingReleaseError("Cannot verify a policy embedding release while Neo4j is offline") from exc
        return require_active(state, profile)


def search_policy_chunks(query, top_k=5):
    check_limit(top_k)
    encoder = get_encoder()
    profile = encoder.profile
    token = policy_release(profile)
    vector = encoder.embed_query(query)
    for _ in range(2):
        live = current_policies()
        desired = chunk_rows(live, encoder)
        if not desired:
            return []
        try:
            with neo4j_session() as session:
                hits = session.execute_read(policy_hits, profile, token, vector, top_k, desired)
        except (Neo4jError, DriverError):
            hits = None
        method = "neo4j"
        if hits is None:
            method = "postgresql"
            # Exact dense search over all current publications includes newly published content.
            vectors = encoder.embed_documents(text for _, text in desired.values())
            scores = [(key, min(1.0, max(0.0, (1 + sum(a * b for a, b in zip(vector, doc, strict=True))) / 2)))
                      for key, doc in zip(desired, vectors, strict=True)]
            hits = sorted(scores, key=lambda row: (-row[1], row[0]))[:top_k]
        if current_policies() == live:
            if policy_release(profile) != token:
                raise EmbeddingReleaseError("Policy vector release changed during retrieval")
            return [{**desired[key][0], "rank": i, "score": score, "retrieval": method}
                    for i, (key, score) in enumerate(hits, 1)]
    raise RuntimeError("Store policies changed during retrieval")
