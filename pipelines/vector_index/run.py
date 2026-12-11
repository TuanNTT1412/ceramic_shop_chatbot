"""Build, verify and publish the Neo4j vector overlay for chatbot retrieval."""

import argparse
from collections import Counter
import json
from pathlib import Path

from app.embedding import get_encoder
from app.embedding_text import embedding_text
from pipelines.commerce import BusinessDataError, policy_snapshot, published_policies
from pipelines.database_config import load_database_env
from pipelines.product_graph.neo4j_io import current_edges, current_nodes, neo4j_session
from pipelines.product_graph.projection import NAMESPACE, digest, require
from pipelines.product_graph.run import write_report

from .domain import MANIFEST, begin_build, build_domain, current_release, expected_chunks, publish
from .neo4j_io import ensure_indexes, index_ready, neighbors, reusable, specs
from .policy import chunk_rows, project_publication, stored_policy_chunks

def product_integrity(session):
    def snapshot(tx):
        nodes = current_nodes(tx, NAMESPACE)
        edges = current_edges(tx, NAMESPACE)
        technical = tx.run("""
            MATCH (n:CPKGSync) RETURN properties(n) AS props ORDER BY n.key
        """).data()
        return {"nodes": len(nodes), "relationships": len(edges), "syncNodes": len(technical),
                "sha256": digest([nodes, sorted(edges, key=lambda e: (e["src"], e["rel"], e["dst"])), technical])}

    return session.execute_read(snapshot)


def build_policies(session, encoder, token, publications, *, verify_only=False):
    ids = {row["policyId"] for row in publications}
    ids.update(row["policyId"] for row in session.execute_read(stored_policy_chunks).values())
    totals = Counter(encoded=0, written=0, deleted=0)
    if ids and not verify_only:
        for policy_id in sorted(ids):
            result = session.execute_write(project_publication, policy_id, encoder, policy_snapshot, build_token=token)
            totals.update({k: v for k, v in result.items() if k != "outcome"})

    live = published_policies()
    desired = chunk_rows(live, encoder)
    stored = session.execute_read(stored_policy_chunks)
    name, label = specs()[1]
    require(index_ready(session, (name, label), encoder.profile.dimension), "Policy vector index is unavailable")
    require(stored.keys() == desired.keys() and all(reusable(stored[k], p) for k, (p, _) in desired.items()),
            "Policy vector coverage differs from the published Policy Service snapshot")
    if stored:
        query = next(iter(stored.values()))["embedding"]
        hits = session.execute_read(neighbors, name, query, len(stored))
        require({r["properties"]["chunkId"] for r in hits} == desired.keys(), "Policy vector index coverage mismatch")
    return {"indexName": name, "indexState": "ONLINE", "codes": [row["code"] for row in live],
            "publicationSnapshotSha256": digest(live), "chunks": len(stored), "outbox": None, **totals}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--domain-only", action="store_true", help="refresh the active domain release and verify existing policy vectors")
    mode.add_argument("--switch-model", action="store_true", help="rebuild both indexes and explicitly activate a different profile")
    parser.add_argument("--output", type=Path, default=MANIFEST)
    args = parser.parse_args()
    load_database_env()
    encoder = get_encoder()
    release = current_release()
    generation, contract, _ = expected_chunks(release, encoder.profile)
    if args.switch_model:
        # Validate the target checkpoint before taking the active indexes offline.
        encoder.embed_documents(embedding_text(next(iter(release[3].values()))))
    publications = published_policies()
    with neo4j_session() as session:
        before = product_integrity(session)
        token = session.execute_write(begin_build, generation, contract, encoder.profile,
                                      switch=args.switch_model, domain_only=args.domain_only)
        ensure_indexes(session, encoder.profile.dimension, replace_incompatible=args.switch_model)
        domain = build_domain(session, encoder, release, token)
        policy = build_policies(session, encoder, token, publications, verify_only=args.domain_only)
        after = product_integrity(session)
        require(before == after, "Product KG or synchronization metadata changed during vector ingestion")
        domain["readyAt"] = session.execute_write(publish, token, encoder.profile.dimension)
    report = {"status": "ready", "domain": domain, "policy": policy, "productGraph": after}
    if not args.domain_only:
        write_report(args.output, report)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except BusinessDataError as exc:
        raise SystemExit(str(exc)) from None
