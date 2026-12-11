"""Project published StorePolicy sections and reconcile policy Outbox events."""

from hashlib import sha256
from urllib.parse import quote

from app.embedding import EmbeddingReleaseError, VECTOR
from app.embedding_text import embedding_text, policy_sections, split_piece
from pipelines.product_graph import outbox
from pipelines.product_graph.projection import require

from .domain import STATE_KEY, domain_state, require_active, require_build
from .neo4j_io import index_ready, lock_state, reusable, specs, write_vectors

POLICY_SECTION_MAX_BYTES = 8000

def published(conn, policy_id=None):
    where = 'WHERE "isActive" AND content IS NOT NULL AND "publishedAt" IS NOT NULL'
    params = ()
    if policy_id is not None:
        where += " AND id = %s"
        params = (policy_id,)
    rows = conn.execute(f"""
        SELECT id AS "policyId", code, title, content, "publishedAt"
        FROM public."StorePolicy" {where} ORDER BY code
    """, params).fetchall()
    for row in rows:
        value = row["publishedAt"]
        row["publishedAt"] = value.isoformat(timespec="milliseconds")
        if value.tzinfo is None:
            row["publishedAt"] += "Z"
    return rows


def chunk_rows(policies, encoder):
    rows = {}
    for parent in policy_sections(policies):
        work = [(0, parent["text"])]
        while work:
            offset, text = work.pop()
            row = {**parent, "text": text}
            formatted = embedding_text(row)
            if len(formatted.encode()) > POLICY_SECTION_MAX_BYTES:
                left, right = split_piece(text)
                require(left and right, "Policy section cannot be split within the model context")
                work.extend([(offset + len(left), right), (offset, left)])
                continue
            require(encoder.fits(formatted), "Canonical policy section exceeds the model context")
            chunk_id = parent["chunkId"]
            if text != parent["text"]:
                chunk_id += f"-{offset}"
            code = parent["sourceId"]
            props = {
                "chunkId": chunk_id, "parentChunkId": parent["chunkId"],
                "policyId": parent["policyId"], "policyCode": code,
                "title": parent["headingPath"][0], "headingPath": parent["headingPath"], "text": text,
                "publishedAt": parent["publishedAt"], "publicationSha256": parent["publicationSha256"],
                **parent["locator"], "startChar": offset, "endChar": offset + len(text),
                "url": "/policies/" + quote(code, safe=""),
                **encoder.profile.metadata(sha256(formatted.encode()).hexdigest()),
            }
            rows[chunk_id] = (props, formatted)
    return rows


def stored_policy_chunks(tx, policy_id=None):
    return {r["chunkId"]: r["props"] for r in tx.run("""
        MATCH (n:PolicyChunk)
        WHERE $policy IS NULL OR n.policyId = $policy
        RETURN n.chunkId AS chunkId, properties(n) AS props
    """, policy=policy_id)}


def event_target(event):
    payload = event["payload"]
    require(isinstance(payload, dict) and payload.get("schemaVersion") == 1
            and isinstance(event["aggregateId"], str) and bool(event["aggregateId"])
            and payload.get("policyId") == event["aggregateId"] and isinstance(payload.get("code"), str)
            and event["eventType"] in outbox.EVENTS["policy"][1], "Invalid store policy event payload")
    return event["aggregateId"]


def prepare(tx, policy_id, desired, profile):
    stored = stored_policy_chunks(tx, policy_id)
    valid_by_hash = {}
    changed = []
    for old in stored.values():
        hash_value = old.get("embeddingContentHash")
        if hash_value and reusable(old, profile.metadata(hash_value)):
            valid_by_hash[hash_value] = old
    for key, (props, text) in desired.items():
        if reusable(stored.get(key), props):
            continue
        existing = valid_by_hash.get(props["embeddingContentHash"])
        changed.append((props, text, existing))
    return stored, changed


def project_publication(tx, policy_id, encoder, read_snapshot, *, build_token=None,
                        renew=None, owned=None):
    release = lock_state(tx, STATE_KEY)
    if build_token is None:
        require_active(release, encoder.profile)
    else:
        require_build(release, build_token)
    key = "policy/" + policy_id
    state = lock_state(tx, key)
    snapshot = read_snapshot(policy_id)
    if snapshot is None:
        return {"outcome": "lost_lease"}
    policies, version = snapshot
    if state.get("version", -1) > version:
        raise ValueError("Store policy projection is ahead of the source")
    desired = chunk_rows(policies, encoder)
    stored, changed = prepare(tx, policy_id, desired, encoder.profile)
    to_encode = [text for _, text, existing in changed if existing is None]
    encoded = []
    for start in range(0, len(to_encode), encoder.batch_size):
        if renew is not None and not renew():
            return {"outcome": "lost_lease"}
        encoded.extend(encoder.embed_documents(to_encode[start:start + encoder.batch_size]))
    vectors = iter(encoded)
    if owned is not None and not owned():
        return {"outcome": "lost_lease"}
    obsolete = list(stored.keys() - desired.keys())
    if obsolete:
        tx.run("MATCH (n:PolicyChunk {policyId:$id}) WHERE n.chunkId IN $keys DELETE n",
               id=policy_id, keys=obsolete).consume()
    if changed:
        ids = {r["chunkId"]: r["elementId"] for r in tx.run("""
            UNWIND $keys AS chunkId MERGE (n:PolicyChunk {chunkId:chunkId})
            RETURN chunkId, elementId(n) AS elementId
        """, keys=[p["chunkId"] for p, _, _ in changed])}
        writes = [{"elementId": ids[p["chunkId"]], "properties": p,
                   "vector": old[VECTOR] if old else next(vectors),
                   "embeddedAt": old["embeddedAt"] if old else None} for p, _, old in changed]
        require(write_vectors(tx, "PolicyChunk", writes) == len(writes), "Incomplete policy vector write")
    result = stored_policy_chunks(tx, policy_id)
    require(result.keys() == desired.keys() and all(reusable(result[k], p) for k, (p, _) in desired.items()),
            "Policy vector contents differ from the source")
    tx.run("MATCH (s:VectorState {key:$key}) SET s.version=$version",
           key=key, version=version).consume()
    return {"outcome": "applied" if changed or obsolete else "already_applied",
            "encoded": len(to_encode), "written": len(changed), "deleted": len(obsolete)}


def reconcile(tx, conn, policy_id, encoder, event, lease_seconds):
    """Legacy SQL adapter retained for isolated worker tests."""
    def read_snapshot(ident):
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if not outbox.owned(conn, event):
                return None
            policies = published(conn, ident)
            version = conn.execute("""
                SELECT coalesce(max("aggregateVersion"), 0) AS version FROM public."OutboxEvent"
                WHERE "aggregateType" = 'STORE_POLICY' AND "aggregateId" = %s
            """, (ident,)).fetchone()["version"]
            require(version >= event["aggregateVersion"] and
                    (not policies or event["payload"]["code"] == policies[0]["code"]),
                    "Store policy event does not match PostgreSQL")
            return policies, version

    return project_publication(
        tx, policy_id, encoder, read_snapshot,
        renew=lambda: outbox.renew(conn, event, lease_seconds),
        owned=lambda: outbox.owned(conn, event),
    )


def worker_ready(tx, profile):
    require_active(domain_state(tx), profile)
    if not index_ready(tx, specs()[1], profile.dimension):
        raise EmbeddingReleaseError("Policy vector index is unavailable")


def sync_event(session, conn, event, encoder, lease_seconds):
    policy_id = event_target(event)
    session.execute_read(worker_ready, encoder.profile)
    return session.execute_write(reconcile, conn, policy_id, encoder, event, lease_seconds)["outcome"]
