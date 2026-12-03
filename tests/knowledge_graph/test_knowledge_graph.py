from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase

from pipelines.cleaning.common import read_json, read_rows
from pipelines.extraction.html_extractor import ExtractionError
from pipelines.knowledge_graph.extract import KnowledgeBase
from pipelines.knowledge_graph.graph import validate_graph
from pipelines.knowledge_graph.run import build


PROJECT = Path(__file__).resolve().parents[2]
REVIEW = PROJECT / "pipelines/knowledge_graph/review.json"


class KnowledgeGraphTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kg, cls.files, cls.release, cls.manifest, cls.fusion, _ = build(PROJECT, REVIEW)
        cls.claims = read_rows(cls.files["claims.jsonl"])
        cls.nodes = read_rows(cls.release["nodes.jsonl"])
        cls.edges = read_rows(cls.release["relationships.jsonl"])

    def test_every_chunk_has_status_and_hold_does_not_publish(self):
        reviews = read_rows(self.files["chunk_review.jsonl"])
        self.assertEqual(len(reviews), 208)
        self.assertEqual(len({r["chunkId"] for r in reviews}), 208)
        self.assertTrue(set(r["status"] for r in reviews) <= {"Extracted", "Hold", "Text-only", "No suitable relation"})
        hold_ids = {h["claimId"] for h in read_rows(self.files["hold_claims.jsonl"])}
        self.assertTrue(hold_ids)
        self.assertFalse(hold_ids & {c["claimId"] for c in self.claims})
        self.assertEqual(sum("CDKGChunk" in n["labels"] for n in self.nodes),
                         sum(r["status"] == "Extracted" for r in reviews))

    def test_equivalent_care_claim_keeps_independent_sources(self):
        claim = next(c for c in self.claims if c.get("object") == "CareAction:stable-display")
        self.assertEqual(claim["evidenceSourceIds"], ["BQ01", "TV05"])
        self.assertEqual({e["sourceScope"]["code"] for e in claim["evidence"]},
                         {"decorative_ceramics_only", "ceramic_gift_and_product_fit"})
        self.assertIn("khi trưng bày đồ gốm trang trí", claim["conditions"])

    def test_scope_and_negative_statements_survive_normalization(self):
        recommendations = [c for c in self.claims if c["subject"] == "Glaze:reactive-firing-glaze"
                           and c.get("object") == "Style:modern"]
        self.assertEqual({c["scope"] for c in recommendations}, {"modern_vase_glaze", "modern_decorative_glaze"})
        self.assertTrue(all(len(c["evidenceSourceIds"]) == 1 for c in recommendations))
        ovens = [c for c in self.claims if c.get("object") == "Usage:oven"]
        self.assertEqual(len(ovens), 1)
        self.assertEqual(ovens[0]["polarity"], "negative")

    def test_can_chi_cycles_and_scoped_cells(self):
        counts = self.manifest["stats"]["claimsByPredicate"]
        self.assertEqual([counts[p] for p in ("HAS_NAP_AM", "HAS_ELEMENT", "GENERATES", "CONTROLS")], [60, 30, 5, 5])
        edge = next(c for c in self.claims if c["subject"] == "Element:wood" and c["predicate"] == "GENERATES")
        self.assertEqual(edge["object"], "Element:fire")
        wood = self.fusion["complementary"]["independentlyScopedPalettes"]["Element:wood"]
        self.assertEqual(wood["PT01"], ["Color:lam-luc"])
        self.assertEqual(wood["PT02"], ["Color:xanh-la-cay"])
        self.assertEqual(wood["PT03"], ["Color:xanh-la-cay"])
        scoped = [e for c in self.claims for e in c["evidence"] if e["sourceId"] == "PT02" and "cells" in e]
        self.assertTrue(scoped)
        self.assertTrue(all({c["columnIndex"] for c in e["cells"]} == {1, 2} for e in scoped))
        self.assertFalse(any("PT03-9f70daac07ae4ab79cbedd73" in e.get("tableId", "")
                             for c in self.claims for e in c["evidence"]))

    def test_bad_prose_and_table_coordinates_are_detected(self):
        kb = KnowledgeBase(PROJECT, read_json(REVIEW)["kbVersion"])
        prose = deepcopy(next(e for c in self.claims for e in c["evidence"] if "textSpan" in e))
        prose["quote"] = "Incorrect text"
        with self.assertRaisesRegex(ExtractionError, "Invalid evidence provenance"):
            kb.verify_evidence(prose)
        table = next(t for t in kb.tables.values() if t["sourceId"] == "PT02")
        with self.assertRaisesRegex(ExtractionError, "outside selected table scope"):
            kb.cell_evidence(table, 2, [3])

    def test_graph_rejects_bad_endpoints_and_cypher_preserves_evidence(self):
        edges = deepcopy(self.edges)
        edges[0]["to"] = "nonexistent"
        with self.assertRaisesRegex(ExtractionError, "Invalid or cross-version edge"):
            validate_graph(self.nodes, edges, self.kg, self.manifest["kbVersion"])
        ev = next(e for e in self.edges if e["type"] == "SUPPORTED_BY")
        self.assertTrue(json.loads(ev["properties"]["evidenceJson"]))
        cypher = self.release["domain_kg.cypher"].decode()
        self.assertIn("CREATE CONSTRAINT cdkg_node_key IF NOT EXISTS", cypher)
        self.assertIn("MERGE (n:CDKGNode", cypher)
        self.assertNotIn("DETACH DELETE", cypher)
