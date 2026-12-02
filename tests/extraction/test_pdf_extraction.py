"""Local, generated PDF fixtures for extraction and publication checks."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf

from pipelines.extraction.html_extractor import ExtractionError
from pipelines.extraction.pdf_extractor import PdfLine, extract_pdf, figure_panel, validate_pdf_records
from pipelines.extraction.run import RESULT_FILES, run_extraction


SOURCE_ID = "PDF01"


def sample_pdf(*, blank_last=False, table=False):
    with pymupdf.open() as doc:
        first = doc.new_page(width=400, height=500)
        first.insert_text((40, 45), "First heading", fontsize=18)
        first.insert_text((40, 75), "First body paragraph", fontsize=10)
        if table:
            for x in (40, 140, 240):
                first.draw_line((x, 100), (x, 160))
            for y in (100, 130, 160):
                first.draw_line((40, y), (240, y))
            for x, y, text in ((50, 122, "Name"), (150, 122, "Value"), (50, 152, "Key"), (150, 152, "20")):
                first.insert_text((x, y), text, fontsize=9)
        second = doc.new_page(width=400, height=500)
        if not blank_last:
            second.insert_text((40, 45), "Second heading", fontsize=18)
            second.insert_text((40, 75), "Second body paragraph", fontsize=10)
        return doc.tobytes()


class PdfExtractorTests(unittest.TestCase):
    def extract(self, raw):
        config = {"pages": [[1, 2]]}
        records, pages = extract_pdf(raw, SOURCE_ID, sha256(raw).hexdigest(), config)
        validate_pdf_records(records, pages, SOURCE_ID, config)
        return records, pages

    def test_multi_page_text_headings_locators_and_stable_ids(self):
        raw = sample_pdf()
        records, pages = self.extract(raw)
        self.assertEqual([record["type"] for record in records], ["heading", "paragraph", "heading", "paragraph"])
        self.assertEqual([record["location"]["pdfPage"] for record in records], [1, 1, 2, 2])
        self.assertEqual([record["location"]["blockIndex"] for record in records], [1, 2, 1, 2])
        self.assertEqual(records[3]["headingPath"], ["Second heading"])
        self.assertEqual(records[3]["location"]["printedPage"], None)
        self.assertTrue(all(page["status"] == "passed" for page in pages))
        self.assertEqual(self.extract(raw)[0], records)
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            for record in records:
                location = record["location"]
                text = doc[location["pdfPage"] - 1].get_textbox(pymupdf.Rect(location["boundingBox"]) + (-1, -1, 1, 1))
                self.assertEqual(text.strip(), record["text"])

    def test_ruled_table_keeps_cells_and_coordinates(self):
        records, pages = self.extract(sample_pdf(table=True))
        table = next(record["table"] for record in records if record["type"] == "table")
        self.assertEqual((table["rowCount"], table["columnCount"]), (2, 2))
        self.assertEqual([[cell["text"] for cell in row["cells"]] for row in table["rows"]],
                         [["Name", "Value"], ["Key", "20"]])
        self.assertTrue(all(len(cell["boundingBox"]) == 4 for row in table["rows"] for cell in row["cells"]))
        self.assertEqual(pages[0]["coveredTextLines"], pages[0]["selectedTextLines"])

    def test_missing_text_layer_is_reported_per_page(self):
        records, pages = self.extract(sample_pdf(blank_last=True))
        self.assertEqual([page["status"] for page in pages], ["passed", "error"])
        self.assertEqual(pages[1]["errors"], ["no_text_layer"])
        self.assertEqual({record["location"]["pdfPage"] for record in records}, {1})

    def test_figure_panel_caption_order_with_slight_row_offset(self):
        right = PdfLine(0, 0, "Right caption", (140, 190, 204, 200), 8, "Helvetica")
        left = PdfLine(1, 0, "Left caption", (45, 190, 103, 200), 8, "Helvetica")
        entries = figure_panel((30, 90, 250, 220), [right, left],
                               [(140, 102, 208, 183), (45, 103, 115, 183)])
        self.assertEqual([entry.lines[0].text for entry in entries if entry.kind == "caption"],
                         ["Left caption", "Right caption"])


class PdfPublicationTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.project = Path(workspace.name)
        self.raw_path = self.write("data/raw/example.pdf", sample_pdf())
        self.write("pipelines/extraction/config.json", {"sources": {}})
        self.write("pipelines/extraction/pdf_config.json", {"pdfSources": {SOURCE_ID: {"pages": [[1, 2]]}}})
        self.register(self.raw_path.read_bytes())

    def write(self, relative, data):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        return path

    def register(self, raw):
        self.write("data/sources.json", [{"sourceId": SOURCE_ID, "title": "Fixture", "format": "pdf",
                                        "file": "data/raw/example.pdf", "sha256": sha256(raw).hexdigest()}])

    def published(self):
        result = self.project / "data/processed/extracted" / SOURCE_ID
        report = self.project / "artifacts/extraction" / f"{SOURCE_ID}_quality_report.json"
        return [(result / name).read_bytes() for name in RESULT_FILES] + [report.read_bytes()]

    def fail(self, message):
        with self.assertRaisesRegex(ExtractionError, message):
            run_extraction(self.project, SOURCE_ID)
        archive = self.project / "archive/data/extraction" / SOURCE_ID
        return json.loads(next(archive.glob("*/failure.json")).read_bytes())

    def test_rejects_wrong_raw_hash(self):
        self.raw_path.write_bytes(sample_pdf(blank_last=True))
        failure = self.fail("SHA-256 does not match")
        self.assertEqual(failure["configuration"], {"pages": [[1, 2]]})

    def test_bad_page_is_archived_without_replacing_published_result(self):
        run_extraction(self.project, SOURCE_ID)
        before = self.published()
        raw = sample_pdf(blank_last=True)
        self.raw_path.write_bytes(raw)
        self.register(raw)
        failure = self.fail("selected PDF pages failed")
        self.assertEqual(failure["pdfPages"][1]["errors"], ["no_text_layer"])
        self.assertEqual(before, self.published())
