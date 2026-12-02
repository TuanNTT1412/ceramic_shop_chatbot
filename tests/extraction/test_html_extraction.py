import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pipelines.extraction.html_extractor import ExtractionError, extract_html, readable_markdown, validate_records
from pipelines.extraction.run import RESULT_FILES, run_extraction


FIXTURE = Path(__file__).with_name("fixtures") / "article.html"
SOURCE_ID = "TEST01"
TITLE = "Tư vấn chọn gốm"
CONFIG = {"titleSelector": "article#post h1", "contentSelector": "article#post .entry", "excludeSelectors": [".share"]}


class HtmlExtractorTests(unittest.TestCase):
    def setUp(self):
        self.raw = FIXTURE.read_bytes()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.soup, self.records = extract_html(self.raw, SOURCE_ID, self.digest, CONFIG)

    def test_order_headings_and_inline_content(self):
        self.assertEqual(
            [r["type"] for r in self.records],
            ["heading", "paragraph", "heading", "list", "heading", "paragraph", "paragraph", "paragraph",
             "caption", "table", "heading", "paragraph"],
        )
        self.assertEqual(self.records[1]["text"], "Chọn đồ gốm, xem hướng dẫn trước.\nGiữ dấu tiếng Việt.")
        self.assertEqual(self.records[8]["headingPath"], [TITLE, "Kiểu dáng", "Chọn theo nhu cầu"])
        self.assertEqual(self.records[-1]["headingPath"], [TITLE, "Kết luận"])
        self.assertEqual(self.records[-1]["text"], "Mua tại cửa hàng mẫu để nhận ưu đãi.")
        self.assertEqual([r["text"] for r in self.records[5:8]],
                         ["Văn bản trực tiếp trong khối.", "Đoạn ở giữa.", "Phần sau đoạn."])
        combined = " ".join(r["text"] for r in self.records)
        for unwanted in ("Giao diện", "Điều hướng", "Giỏ hàng", "Chia sẻ mạng", "không hiển thị", "Dòng script", "Dòng CSS"):
            self.assertNotIn(unwanted, combined)

    def test_lists_tables_captions_and_links(self):
        listing = self.records[3]
        nested = listing["list"]["items"][0]["lists"][0]
        self.assertEqual(nested, {"ordered": True, "start": "3", "items": [
            {"text": "Dáng trụ", "lists": []}, {"text": "Dáng bầu", "lists": []},
        ]})
        self.assertEqual(listing["links"][0]["href"], "#bat")
        self.assertEqual(self.records[8]["text"], "Chú thích ảnh.")
        table = self.records[9]
        self.assertEqual(table["table"]["caption"], "So sánh.")
        rows = table["table"]["rows"]
        self.assertEqual([row["section"] for row in rows], ["thead", "tbody", "tbody"])
        self.assertEqual(rows[0]["cells"][1]["colSpan"], "2")
        self.assertEqual(rows[1]["cells"][0]["rowSpan"], "2")
        self.assertEqual(rows[2]["cells"][1]["text"], "Quà tặng")
        self.assertEqual(table["links"][0]["href"], "/binh")
        self.assertEqual(self.records[1]["links"][0]["href"], "/huong-dan?muc=gom&loai=su")
        markup = readable_markdown(self.records)
        self.assertIn("    3. Dáng trụ", markup)
        self.assertIn('<th rowspan="1" colspan="2">Công dụng</th>', markup)

    def test_stable_records_and_resolvable_locations(self):
        _, repeated = extract_html(self.raw, SOURCE_ID, self.digest, CONFIG)
        self.assertEqual(self.records, repeated)
        counts = validate_records(self.soup, self.records, {"sourceId": SOURCE_ID, "title": TITLE})
        self.assertEqual(sum(counts.values()), len(self.records))
        record = self.records[7]
        node = self.soup.select_one(record["location"]["selector"])
        self.assertEqual(node.name, "div")
        self.assertIn("Phần sau đoạn.", str(list(node.children)[record["location"]["childNodeRange"][0] - 1]))

    def test_reject_ambiguous_body(self):
        with self.assertRaisesRegex(ExtractionError, "Article body must match exactly one"):
            extract_html(self.raw, SOURCE_ID, self.digest, {**CONFIG, "contentSelector": "div"})


class ExtractionRunTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.raw = self.write("data/raw/fixture.html", FIXTURE.read_bytes())
        self.source = {
            "sourceId": SOURCE_ID, "title": TITLE, "file": "data/raw/fixture.html",
            "format": "html", "sha256": hashlib.sha256(self.raw.read_bytes()).hexdigest(),
        }
        self.write_registry()
        self.write("pipelines/extraction/config.json", json.dumps({"sources": {SOURCE_ID: CONFIG}}).encode())
        self.target = self.project / "data/processed/extracted" / SOURCE_ID
        self.report = self.project / "artifacts/extraction" / f"{SOURCE_ID}_quality_report.json"
        self.runs = self.project / "archive/data/extraction" / SOURCE_ID

    def write(self, relative, content):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def write_registry(self):
        self.write("data/sources.json", json.dumps([self.source]).encode())

    def published(self):
        return [(self.target / name).read_bytes() for name in RESULT_FILES] + [self.report.read_bytes()]

    def test_publish_and_repeat_with_identical_bytes(self):
        raw_before = self.raw.read_bytes()
        run_extraction(self.project, SOURCE_ID)
        first = self.published()
        run_extraction(self.project, SOURCE_ID)
        self.assertEqual(first, self.published())
        manifest = json.loads(first[2])
        self.assertEqual(manifest["rawSha256"], self.source["sha256"])
        for name, content in zip(RESULT_FILES[:2], first):
            self.assertEqual(manifest["outputs"][name]["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(raw_before, self.raw.read_bytes())

    def test_checksum_mismatch_archived_without_outputs(self):
        self.raw.write_bytes(b"changed")
        with self.assertRaisesRegex(ExtractionError, "SHA-256 does not match"):
            run_extraction(self.project, SOURCE_ID)
        failure = json.loads(next(self.runs.glob("*/failure.json")).read_bytes())
        self.assertEqual(failure["configuration"], CONFIG)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.report.exists())

    def test_invalid_extracted_candidate_kept_separate(self):
        run_extraction(self.project, SOURCE_ID)
        first = self.published()
        self.source["title"] = "Sai tiêu đề"
        self.write_registry()
        with self.assertRaisesRegex(ExtractionError, "registered article title"):
            run_extraction(self.project, SOURCE_ID)
        failure_path = next(self.runs.glob("*/failure.json"))
        self.assertTrue((failure_path.parent / "candidate/extracted.jsonl").is_file())
        self.assertEqual(json.loads(failure_path.read_bytes())["validationStatus"], "failed")
        self.assertEqual(first, self.published())

    def test_report_failure_restores_previous_valid_run(self):
        run_extraction(self.project, SOURCE_ID)
        first = self.published()
        revised = self.raw.read_bytes().replace("Đoạn ở giữa.".encode(), "Đoạn đã sửa.".encode())
        self.raw.write_bytes(revised)
        self.source["sha256"] = hashlib.sha256(revised).hexdigest()
        self.write_registry()
        with patch("pathlib.Path.replace", side_effect=OSError("report unavailable")):
            with self.assertRaisesRegex(ExtractionError, "report unavailable"):
                run_extraction(self.project, SOURCE_ID)
        self.assertEqual(first, self.published())
        self.assertTrue(next(self.runs.glob("*/failure.json")).is_file())
