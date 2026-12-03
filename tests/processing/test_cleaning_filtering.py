from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pipelines.cleaning.common import read_rows, stage_source
from pipelines.cleaning.run import clean_records, normalize, render
from pipelines.extraction.html_extractor import ExtractionError
from pipelines.filtering.run import filter_records, validate_decisions


TEST_SOURCE = {"sourceId": "FIX01", "topics": ["K02"]}
REASONS = {
    "care": "Care under the stated conditions.",
    "commercial": "Store promotion.",
    "context_only": "Supporting source context.",
    "unresolved_extraction": "Unresolved glyph.",
    "source_condition_unclear": "Missing context.",
}


def fixture(text, **extra):
    return {
        "recordId": "FIX01-1", "sourceId": "FIX01", "order": 1, "type": "paragraph",
        "headingPath": ["Care"], "text": text, "location": {"selector": "main p"},
        "extractionMethod": "html_css_dom", "flags": [], **extra,
    }


def policy(groups=(), splits=None):
    return {"groups": groups, "splits": splits or {}, "answerConstraints": ["follow_product_care"],
            "scope": "fixture_scope"}


class CleaningTests(TestCase):
    def test_formatting_preserves_negation_and_visible_hyphens(self):
        original = "\u200bKho\u0302ng\u00a0 du\u0300ng\r\n\t  porce\u00ad\n\u0020lain \x07co-\noperate"
        normalized, actions = normalize(original)
        self.assertEqual(normalized, "Không dùng\nporcelain co-\noperate")
        self.assertIn("unicode_nfc", actions)
        self.assertIn("format_control_to_space", actions)

    def test_duplicate_locations_and_glyphs_remain_traceable(self):
        first = fixture("5H", flags=["suspected_fraction_glyph"])
        second = fixture("5H", recordId="FIX01-2", order=2, location={"pdfPage": 2})
        rows = clean_records([first, second], TEST_SOURCE, {})
        self.assertEqual(rows[0]["cleanedText"], "5H")
        self.assertEqual(rows[0]["extractionFlagDispositions"]["suspected_fraction_glyph"], "needs_review")
        self.assertEqual(rows[1]["duplicateCandidate"]["location"], first["location"])
        self.assertEqual(rows[1]["occurrences"][0]["location"], second["location"])

    def test_failed_publish_preserves_good_stage_output(self):
        with TemporaryDirectory() as root:
            path = Path(root).resolve()
            stage_source(path, TEST_SOURCE, "cleaning", "cleaned",
                         lambda: ({"cleaned.jsonl": b'{"valid":true}\n'}, {"status": "passed"}))

            def invalid():
                raise ValueError("invalid upstream data")

            with self.assertRaisesRegex(ExtractionError, "invalid upstream data"):
                stage_source(path, TEST_SOURCE, "cleaning", "cleaned", invalid)
            self.assertEqual(read_rows((path / "data/processed/cleaned/FIX01/cleaned.jsonl").read_bytes()),
                             [{"valid": True}])
            self.assertEqual(len(list(path.glob("archive/data/cleaning/FIX01/*/failure.json"))), 1)


class FilteringTests(TestCase):
    def test_selected_record_can_require_context_excluded_from_standalone_use(self):
        intro = fixture("Select a cup by capacity.", type="heading")
        detail = fixture("Consider their usual serving size.", recordId="FIX01-2", order=2)
        rows = clean_records([intro, detail], TEST_SOURCE, {})
        reviewed = policy(groups=[{"orders": "2", "status": "SELECTED", "reason": "care",
                                   "requiredContextOrders": [1]}])
        decisions = filter_records(rows, reviewed, REASONS)
        validate_decisions(rows, decisions)
        self.assertEqual(decisions[0]["selectionStatus"], "EXCLUDED")
        self.assertEqual(decisions[1]["requiredContextRecordIds"], [intro["recordId"]])
        decisions[0]["reasonCode"] = "commercial"
        with self.assertRaisesRegex(ExtractionError, "lacks usable context"):
            validate_decisions(rows, decisions)

    def test_split_covers_original_and_associates_link_with_its_fragment(self):
        original = "Do not soak. Visit our shop."
        raw = fixture(original, links=[{"text": "our shop", "href": "/shop", "selector": "main p a"}])
        rows = clean_records([raw], TEST_SOURCE, {})
        rules = [
            {"before": None, "status": "SELECTED", "reason": "care"},
            {"before": "Visit our shop", "status": "EXCLUDED", "reason": "commercial"},
        ]
        reviewed = policy(splits={"1": rules})
        decisions = filter_records(rows, reviewed, REASONS)
        validate_decisions(rows, decisions)
        self.assertEqual(decisions, filter_records(rows, reviewed, REASONS))
        self.assertEqual([row["cleanedText"] for row in decisions], ["Do not soak.", "Visit our shop."])
        self.assertEqual(decisions[0]["links"], [])
        self.assertEqual(decisions[1]["links"], raw["links"])
        self.assertEqual(decisions[1]["textSpan"]["start"], 13)

    def test_unresolved_flag_overrides_selection(self):
        rows = clean_records([fixture("Measure 5H.", flags=["suspected_fraction_glyph"])], TEST_SOURCE, {})
        reviewed = policy(groups=[{"orders": "1", "status": "SELECTED", "reason": "care"}])
        decisions = filter_records(rows, reviewed, REASONS)
        validate_decisions(rows, decisions)
        self.assertEqual(decisions[0]["selectionStatus"], "HOLD")

    def test_reviewed_pdf_wrap_can_be_selected_without_changing_source_text(self):
        raw = fixture("Earthenware before vitrifica-\ntion.", location={"pdfPage": 5},
                      flags=["source_word_wrap"])
        rows = clean_records([raw], TEST_SOURCE, {})
        rule = {"orders": "1", "status": "SELECTED", "reason": "care"}
        self.assertEqual(filter_records(rows, policy(groups=[rule]), REASONS)[0]["selectionStatus"], "HOLD")
        rule["verifiedWrap"] = "Checked the printed line break."
        decisions = filter_records(rows, policy(groups=[rule]), REASONS)
        validate_decisions(rows, decisions)
        self.assertEqual(decisions[0]["selectionStatus"], "SELECTED")
        self.assertEqual(decisions[0]["cleanedText"], rows[0]["cleanedText"])
        self.assertEqual(decisions[0]["technicalReview"]["location"], raw["location"])
        rows[0]["extractionFlagDispositions"]["suspected_fraction_glyph"] = "needs_review"
        self.assertEqual(filter_records(rows, policy(groups=[rule]), REASONS)[0]["selectionStatus"], "HOLD")

    def test_table_reading_view_respects_scope_and_keeps_all_cells_in_data(self):
        def cell(text):
            return {"type": "data", "text": text, "rowSpan": "1", "colSpan": "1"}

        table = {"caption": None, "rows": [
            {"isHeader": True, "cells": [cell("Element"), cell("Colour"), cell("Direction")]},
            {"isHeader": False, "cells": [cell("Wood"), cell("Green"), cell("East")]},
        ]}
        rows = clean_records([fixture("Wood Green East", type="table", table=table)], TEST_SOURCE, {})
        reviewed = policy(groups=[{"orders": "1", "status": "SELECTED", "reason": "care",
                                   "tableColumns": [1, 2]}])
        decisions = filter_records(rows, reviewed, REASONS)
        validate_decisions(rows, decisions)
        markdown = render(decisions, scoped_tables=True).decode()
        self.assertIn("Green", markdown)
        self.assertNotIn("East", markdown)
        self.assertEqual(decisions[0]["table"], table)
