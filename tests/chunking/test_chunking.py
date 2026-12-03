from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pipelines.chunking.corpus import Context, audit, build_corpus
from pipelines.chunking.run import publish
from pipelines.extraction.html_extractor import ExtractionError


def row(order, text, *, status="SELECTED", reason="consumer_basics", refs=(), **extra):
    rid = f"FIX01-{order}"
    location = {"elementIndex": order}
    return {
        "sourceId": "FIX01", "topics": ["K01"], "recordId": rid, "parentRecordIds": [rid],
        "order": order, "headingPath": ["Ceramics"], "type": "paragraph", "originalText": text,
        "cleanedText": text, "location": location, "occurrences": [{"location": location}],
        "scope": {"code": "scope"}, "answerConstraints": ["keep_conditions"],
        "knowledgeVerification": "not_expert_verified", "selectionStatus": status,
        "reasonCode": reason, "requiredContextRecordIds": list(refs), **extra,
    }


def config(max_target=12, limit=24, bundles=None):
    return {"maxTargetTokens": max_target, "maxTokens": limit, "tokenizer": {"name": "test-whitespace"},
            "contextBundles": bundles or {}}


def count(text):
    return len(text.split())


class CorpusTests(TestCase):
    def test_grouping_preserves_gaps_and_required_heading(self):
        rows = [row(1, "Ceramics", status="EXCLUDED", reason="context_only", type="heading"),
                row(2, "Do not soak.", refs=["FIX01-1"]), row(3, "Dry fully."),
                row(4, "Promotion.", status="EXCLUDED", reason="commercial_content"),
                row(5, "Use a dry cloth.")]
        chunks, _, coverage = build_corpus(rows, config(), count)
        self.assertEqual([c["recordIds"] for c in chunks], [["FIX01-2", "FIX01-3"], ["FIX01-5"]])
        self.assertEqual(chunks[0]["contextRecordIds"], ["FIX01-1"])
        self.assertEqual(chunks[0]["text"], "Do not soak.\n\nDry fully.")
        self.assertEqual(coverage["coveredProseCharacters"], sum(len(rows[i]["cleanedText"]) for i in [1, 2, 4]))
        self.assertEqual(build_corpus(rows, config(), count)[0], chunks)

    def test_rejects_unreviewed_context_and_other_sources(self):
        selected = row(2, "Dry fully.", refs=["FIX01-1"])
        held = row(1, "Uncertain.", status="HOLD", reason="uncertain_claim")
        with self.assertRaisesRegex(ExtractionError, "Invalid context"):
            Context([held, selected], [])
        other = row(1, "Elsewhere.", sourceId="FIX02")
        with self.assertRaisesRegex(ExtractionError, "Invalid context"):
            Context([other, selected], [])

    def test_mutual_group_is_explicit_and_other_cycles_fail(self):
        first = row(1, "Qualification.", refs=["FIX01-2"])
        second = row(2, "Method.", refs=["FIX01-1"])
        with self.assertRaisesRegex(ExtractionError, "Cyclic context"):
            Context([first, second], [])
        context = Context([first, second], [[1, 2]])
        self.assertEqual(context.for_records(["FIX01-1"]), ["FIX01-2"])
        self.assertEqual(context.for_records(["FIX01-1", "FIX01-2"]), [])
        second["requiredContextRecordIds"].clear()
        with self.assertRaisesRegex(ExtractionError, "not fully mutual"):
            Context([first, second], [[1, 2]])

    def test_scoped_table_splits_by_row_keeps_header_and_preserves_full_copy(self):
        def line(values, header=False):
            return {"isHeader": header, "cells": [{"text": value, "rowSpan": "1", "colSpan": "1"}
                                                 for value in values]}

        data = {"caption": "Colours", "rows": [
            line(["Element", "Colour", "Other"], True),
            line(["Wood", "Green\nBlue-green", "Ignore"]), line(["Water", "Black", "Ignore"]),
        ]}
        table = row(1, "Full source table", type="table", table=data,
                    scope={"code": "scope", "tableColumns": [1, 2]})
        hold = row(2, "Unreviewed source table", type="table", status="HOLD", table=data)
        settings = config(max_target=9)
        chunks, tables, stats = build_corpus([table, hold], settings, count)
        self.assertEqual(len(chunks), 2)
        self.assertEqual([t["selectionStatus"] for t in tables], ["SELECTED", "HOLD"])
        self.assertEqual(tables[0]["table"], data)
        self.assertEqual(stats["coveredTableCells"], 6)
        self.assertEqual([[r["rowIndex"] for r in c["segments"][0]["tableRows"]] for c in chunks], [[1, 2], [1, 3]])
        self.assertTrue(all("Ignore" not in c["text"] and c["recordIds"] == ["FIX01-1"] for c in chunks))
        self.assertIn("Wood | Green<br>Blue-green", chunks[0]["text"])
        self.assertEqual(chunks[0]["segments"][0]["tableRows"][1]["cells"][1]["text"], "Green\nBlue-green")
        with self.assertRaisesRegex(ExtractionError, "Incomplete or repeated table cell"):
            audit(chunks[:1], Context([table, hold], []), settings, count)

    def test_rejects_over_budget_without_truncating_and_detects_tampering(self):
        rows = [row(1, "This condition must remain intact.")]
        with self.assertRaisesRegex(ExtractionError, "Atomic unit exceeds"):
            build_corpus(rows, config(max_target=2, limit=3), count)
        chunks, _, _ = build_corpus(rows, config(), count)
        damaged = deepcopy(chunks)
        damaged[0]["segments"][0]["location"]["elementIndex"] = 42
        with self.assertRaisesRegex(ExtractionError, "Source segment changed"):
            audit(damaged, Context(rows, []), config(), count)

    def test_existing_immutable_release_is_not_overwritten(self):
        with TemporaryDirectory() as folder:
            project = Path(folder).resolve()
            archive = project / "archive/data/chunking"
            for attempt in ("first", "second"):
                (archive / attempt).mkdir(parents=True)
            publish(project, archive / "first", "kb-test", {"manifest.json": b"correct"}, {"report.json": b"passed"})
            with self.assertRaisesRegex(ExtractionError, "Immutable release differs"):
                publish(project, archive / "second", "kb-test", {"manifest.json": b"changed"}, {"report.json": b"wrong"})
            for path in ("data/processed/chunks", "data/releases/kb-test"):
                self.assertEqual((project / path / "manifest.json").read_bytes(), b"correct")
            self.assertEqual((project / "artifacts/chunking/report.json").read_bytes(), b"passed")
