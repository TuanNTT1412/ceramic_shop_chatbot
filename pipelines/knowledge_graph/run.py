"""Build, export, validate, and import the new chatbot's Domain Knowledge Graph."""

import argparse
from collections import Counter
from pathlib import Path
import re
import sys
import unittest
from uuid import uuid4

from pipelines.cleaning import common
from pipelines.chunking.corpus import require
from pipelines.chunking.run import publish, same_files

from .extract import Extraction, KnowledgeBase
from .graph import EDGE_TYPES, NAMESPACE, PIPELINE, PREDICATES, SCHEMA, project_graph, reconcile, validate_graph
from .neo4j_io import browser_export, cypher_export, import_and_verify


STAGE = "knowledge_graph"


def schema_document():
    return {
        "schemaVersion": SCHEMA, "namespace": NAMESPACE,
        "uniqueConstraint": {"label": "CDKGNode", "property": "key", "type": "UNIQUENESS"},
        "identity": {
            "graphNodeKey": "kgVersion/kind/id", "domainEntityId": "DomainType:stable-slug",
            "claimIdentity": ["subject", "predicate", "objectOrValue", "scope", "conditions", "claimType", "polarity"],
        },
        "nodeKinds": ["Release", "Source", "Chunk", "Claim", "Entity"],
        "domainTypes": sorted({kind for pair in PREDICATES.values() for side in pair for kind in side} - {"Value"}),
        "edges": {name: {"from": pair[0], "to": pair[1]} for name, pair in sorted(EDGE_TYPES.items())},
        "predicates": {name: {"subject": sorted(types[0]), "objectOrValue": sorted(types[1])}
                       for name, types in sorted(PREDICATES.items())},
    }


def chunk_reviews(kb, review, claims, holds):
    published, held = {}, {}
    for collection, registry in ((claims, published), (holds, held)):
        for claim in collection:
            for cid in claim["evidenceChunkIds"]:
                registry.setdefault(cid, []).append(claim["claimId"])
    no_relation = {
        c["chunkId"] for c in kb.chunks.values()
        if all(s["sourceOrder"] in review["noRelation"].get(c["sourceId"], []) for s in c["segments"])
    }
    reasons = {
        "Extracted": "Có ít nhất một claim qua rà soát phát triển.",
        "Hold": "Có candidate cần làm rõ trước khi xuất graph.",
        "No suitable relation": "Đoạn dẫn hoặc kết luận không có quan hệ độc lập trong ontology.",
        "Text-only": "Giữ trong KB văn bản, chưa chọn làm claim độc lập trong đợt này.",
    }
    audit = []
    for cid, chunk in sorted(kb.chunks.items()):
        status = ("Extracted" if cid in published else "Hold" if cid in held else
                  "No suitable relation" if cid in no_relation else "Text-only")
        audit.append({"chunkId": cid, "sourceId": chunk["sourceId"], "topics": chunk["topics"],
                      "contentType": chunk["contentType"], "headingPath": chunk["headingPath"], "status": status,
                      "reason": reasons[status], "selectedClaimIds": sorted(published.get(cid, [])),
                      "holdClaimIds": sorted(held.get(cid, []))})
    return audit


def build(project, review_path):
    review_bytes = review_path.read_bytes()
    review = common.read_json(review_path)
    kb = KnowledgeBase(project, review["kbVersion"])
    extractor = Extraction(kb, review)
    proposed_entities, candidates = extractor.run()
    claims, holds, entities, aliases, fusion = reconcile(proposed_entities, candidates, kb, review)
    reviews = chunk_reviews(kb, review, claims, holds)
    schema = schema_document()
    inputs = {
        "kbManifestSha256": kb.baseline["kb/manifest.json"],
        "kbCorpusSha256": kb.baseline["kb/chunks.jsonl"], "kbTablesSha256": kb.baseline["kb/tables.jsonl"],
        "curationSha256": common.digest(review_bytes), "ontologySha256": common.digest(common.json_bytes(schema)),
        "claimsSha256": common.digest(common.jsonl(claims)), "entitiesSha256": common.digest(common.jsonl(entities)),
    }
    identity = {"kbVersion": review["kbVersion"], "namespace": NAMESPACE,
                "schemaVersion": SCHEMA, "pipelineVersion": PIPELINE, "inputs": inputs}
    kg = f"kg-v{SCHEMA}-{common.digest(common.json_bytes(identity))[:20]}"
    nodes, edges = project_graph(kg, kb, claims, entities)
    files = {
        "entities.jsonl": common.jsonl(entities), "candidate_claims.jsonl": common.jsonl(candidates),
        "claims.jsonl": common.jsonl(claims), "hold_claims.jsonl": common.jsonl(holds),
        "aliases.json": common.json_bytes(aliases), "reconciliation_report.json": common.json_bytes(fusion),
        "chunk_review.jsonl": common.jsonl(reviews),
    }
    release = {
        "schema.json": common.json_bytes(schema), "nodes.jsonl": common.jsonl(nodes),
        "relationships.jsonl": common.jsonl(edges), "domain_kg.cypher": cypher_export(nodes, edges),
        "browser_queries.cypher": browser_export(kg),
    }
    require(common.read_rows(release["nodes.jsonl"]) == nodes and common.read_rows(release["relationships.jsonl"]) == edges,
            "Graph export JSONL round-trip failed")
    status_counts = Counter(r["status"] for r in reviews)
    require(len(reviews) == len(kb.chunks) and status_counts["Extracted"] == sum(
        "CDKGChunk" in n["labels"] for n in nodes
    ), "Chunk audit vs. graph mismatch")
    by_source = {}
    for sid in sorted(kb.sources):
        matching = [c for c in candidates if any(e["sourceId"] == sid for e in c["evidence"])]
        by_source[sid] = {"candidates": len(matching), "claimsSupported": sum(sid in c["evidenceSourceIds"] for c in claims),
                          "chunkStatuses": dict(Counter(r["status"] for r in reviews if r["sourceId"] == sid))}
    by_topic = {
        t: sum(any(t in kb.chunks[e["chunkId"]]["topics"] for e in c["evidence"]) for c in claims)
        for t in sorted({t for s in kb.sources.values() for t in s["topics"]})
    }
    stats = {
        "kbChunkCount": len(kb.chunks), "chunkStatuses": dict(status_counts), "chunksReferenced": status_counts["Extracted"],
        "lexicalFormsBeforeNormalization": len(extractor.terms), "canonicalEntitiesBeforeClaimSelection": len(proposed_entities),
        "canonicalPublishedEntities": len(entities), "approvedAliasCount": fusion["alias"]["approvedForms"],
        "candidateClaims": len(candidates), "selectedClaims": len(claims), "holdCandidates": len(holds),
        "multiSourceClaims": sum(len(c["evidenceSourceIds"]) > 1 for c in claims),
        "mergedClaims": len(fusion["duplicate"]), "differentScopeCases": len(fusion["differentScope"]),
        "inconsistenciesFound": len(fusion["inconsistency"]), "unresolvedAliasCases": len(fusion["unresolved"]),
        "evidenceItems": sum(len(c["evidence"]) for c in claims),
        "nodes": len(nodes), "edges": len(edges),
        "nodesByPrimaryKind": dict(sorted(Counter(n["labels"][1] for n in nodes).items())),
        "domainEntitiesByType": dict(sorted(Counter(e["domainType"] for e in entities).items())),
        "edgesByType": dict(sorted(Counter(e["type"] for e in edges).items())),
        "claimsByPredicate": dict(sorted(Counter(c["predicate"] for c in claims).items())),
        "claimsByTopic": by_topic, "multiTopicCountsOverlap": True, "bySource": by_source,
    }
    limitations = {
        "kbLimitations": kb.manifest["limitations"],
        "kgLimitations": ["Các đoạn Text-only vẫn dùng được qua KB văn bản.",
                          "Màu PT01, PT02 và PT03 được công bố theo từng phạm vi nguồn.",
                          "Kết quả chỉ qua rà soát ở mức phát triển."],
    }
    manifest = {"kgVersion": kg, **identity, "status": "passed",
                "sourceIds": sorted(kb.sources), "stats": stats, "limitations": limitations,
                "files": {k: common.digest(v) for k, v in sorted(release.items())}}
    release["manifest.json"] = common.json_bytes(manifest)
    quality = {
        "status": "passed", "kgVersion": kg, "kbVersion": review["kbVersion"],
        "checks": {"schema": True, "claimReview": True, "evidenceSpansAndCells": True,
                   "multisourceEvidenceRetained": True, "graphEndpoints": True, "upstreamHashesUnchanged": True,
                   "completeChunkAudit": True, "K05CanChi60NapAm30": True},
        "upstreamFilesVerified": len(kb.paths), "evidenceItemsVerified": stats["evidenceItems"],
        "contentReview": "development_reviewed", "independentExpertReview": "not_performed",
    }
    kb.verify_unchanged()
    require(review_path.read_bytes() == review_bytes, "Review configuration changed during build")
    return kg, files, release, manifest, fusion, quality


def tests(project):
    suites = {}
    for suite in ("extraction", "processing", "chunking", "knowledge_graph"):
        loaded = unittest.TestLoader().discover(str(project / "tests" / suite))
        result = unittest.TextTestRunner(stream=sys.stderr).run(loaded)
        require(result.wasSuccessful() and result.testsRun, f"Failed test suite: {suite}")
        suites[suite] = result.testsRun
    return {"status": "passed", "cases": sum(suites.values()), "suites": suites}


def make_run(project):
    run_dir = project / "archive/data" / STAGE / uuid4().hex
    require(run_dir.resolve().is_relative_to(project), "Graph archive outside project")
    run_dir.mkdir(parents=True)
    return run_dir


def report(path, data):
    common.atomic_write(path, common.json_bytes(data))


def build_command(project, args, review_path):
    run_dir = make_run(project)
    try:
        result = build(project, review_path)
        kg, files, release, manifest, fusion, quality = result
        if args.verify_repeatability:
            require(result == build(project, review_path), "KG rebuild differed from first build")
            quality["repeatability"] = {"status": "passed", "passes": 2, "dataFilesCompared": len(files) + len(release)}
        if args.run_tests:
            quality["tests"] = tests(project)
        reports = {"extraction_summary.json": common.json_bytes(manifest), "fusion_report.json": common.json_bytes(fusion),
                   "quality_report.json": common.json_bytes(quality)}
        for name in ("neo4j_roundtrip.json", "graph_query_results.json"):
            path = project / "artifacts" / STAGE / name
            existing = common.read_json(path) if path.is_file() else {}
            reports[name] = common.json_bytes(existing if existing.get("kgVersion") == kg else
                                               {"status": "not_run", "kgVersion": kg})
        details = {"status": "staged", "kgVersion": kg, "kbVersion": manifest["kbVersion"], "inputHashes": manifest["inputs"]}
        report(run_dir / "run.json", details)
        publish(project, run_dir, kg, files, reports, stage=STAGE, output=STAGE, release_files=release)
        report(run_dir / "run.json", {**details, "status": "passed"})
        print(f"{kg}: {manifest['stats']['selectedClaims']} claims, {manifest['stats']['nodes']} nodes, "
              f"{manifest['stats']['edges']} edges")
    except Exception as exc:
        report(run_dir / "failure.json", {"status": "failed", "reason": str(exc), "review": review_path.name})
        raise


def validate_release(project, kg, review_path):
    require(bool(re.fullmatch(r"kg-v\d+-[0-9a-f]{20}", kg)), "Invalid KG version")
    version, _, release, manifest, _, _ = build(project, review_path)
    path = project / "data/releases" / version
    require(version == kg and path.resolve().is_relative_to((project / "data/releases").resolve())
            and same_files(path, release), "Release differs from deterministic graph build")
    nodes = common.read_rows(release["nodes.jsonl"])
    edges = common.read_rows(release["relationships.jsonl"])
    validate_graph(nodes, edges, kg, manifest["kbVersion"])
    return nodes, edges


def import_command(project, args, review_path):
    run_dir = make_run(project)
    try:
        nodes, edges = validate_release(project, args.kg_version, review_path)
        finished, queries = import_and_verify(args.kg_version, nodes, edges,
                                              inline_check=args.verify_cypher, no_auth=args.no_auth)
        folder = project / "artifacts" / STAGE
        report(folder / "neo4j_roundtrip.json", finished)
        report(folder / "graph_query_results.json", queries)
        report(run_dir / "run.json", finished)
        print(f"Verified {finished['nodes']} nodes, {finished['relationships']} edges and {queries['queryCount']} queries")
    except Exception as exc:
        # Neo4j exception text may carry deployment details; keep the persisted failure secret-free.
        report(run_dir / "failure.json", {"status": "failed", "operation": "neo4j_import",
                                          "kgVersion": args.kg_version, "errorType": type(exc).__name__})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="Build, validate, and export JSONL and Cypher")
    build_parser.add_argument("--verify-repeatability", action="store_true")
    build_parser.add_argument("--run-tests", action="store_true")
    validate_parser = commands.add_parser("validate", help="Verify a release against validated inputs")
    validate_parser.add_argument("--kg-version", required=True)
    import_parser = commands.add_parser("import", help="Validate and import a release twice, then query Neo4j")
    import_parser.add_argument("--kg-version", required=True)
    import_parser.add_argument("--verify-cypher", action="store_true")
    import_parser.add_argument("--no-auth", action="store_true", help="Only for an isolated, unauthenticated loopback Neo4j")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[2]
    review_path = Path(__file__).with_name("review.json")
    if args.command == "build":
        build_command(project, args, review_path)
    elif args.command == "import":
        import_command(project, args, review_path)
    else:
        nodes, edges = validate_release(project, args.kg_version, review_path)
        print(f"Validated {len(nodes)} nodes, {len(edges)} edges")


if __name__ == "__main__":
    main()
