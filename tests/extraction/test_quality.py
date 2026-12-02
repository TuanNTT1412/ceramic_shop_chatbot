"""Regression checks for article structures observed in the nine snapshots."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pipelines.extraction.html_extractor import extract_html, readable_markdown, validate_records
from pipelines.extraction.quality import check_coverage
from pipelines.extraction.run import write_candidate


HTML = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<header><h1>Tiêu đề</h1></header><p id="lead">Sapo trước nội dung.</p>
<article>
  <p>Có <a href="/noi-dung">liên kết</a>.</p>
  <p><img src="a.jpg"></p><div class="legacy-caption">Chú thích kiểu cũ</div>
  <figure><img src="b.jpg"><figcaption>Chú thích trong HTML lỗi</figcaption></img></figure>
  <p><a href="/anh"><img src="c.jpg"></a></p>
  <p>&nbsp;</p><div class="share"><p>Nút chia sẻ</p></div>
  <table><tbody>
    <tr><td>Tên</td><td colspan="2">Giá trị</td></tr>
    <tr><th scope="row">Kim</th><td>Trắng</td><td>Kim loại</td></tr>
  </tbody></table>
</article><p id="byline">Ghi tên tác giả</p>
</body></html>""".encode()
CONFIG = {
    "titleSelector": "h1",
    "contentSelector": "article",
    "additionalContentSelectors": ["#byline", "#lead"],
    "captionSelectors": [".legacy-caption"],
    "excludeSelectors": [".share"],
    "tableHeaderSelectors": ["tbody > tr:first-child"],
}


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.soup, self.records = extract_html(HTML, "TEST01", sha256(HTML).hexdigest(), CONFIG)

    def test_multiple_regions_caption_and_td_headers(self):
        self.assertEqual(
            [record["type"] for record in self.records],
            ["heading", "paragraph", "paragraph", "caption", "caption", "paragraph", "table", "paragraph"],
        )
        self.assertEqual(self.records[1]["text"], "Sapo trước nội dung.")
        self.assertEqual(self.records[-1]["text"], "Ghi tên tác giả")
        self.assertEqual(self.records[4]["text"], "Chú thích trong HTML lỗi")
        self.assertEqual(self.records[5]["links"][0]["href"], "/anh")
        table = self.records[6]["table"]["rows"]
        self.assertTrue(table[0]["isHeader"])
        self.assertEqual(table[0]["cells"][1]["colSpan"], "2")
        self.assertFalse(table[1]["isHeader"])
        self.assertIn('<th rowspan="1" colspan="2">Giá trị</th>', readable_markdown(self.records))
        result = check_coverage(self.soup, self.records, CONFIG)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["excludedInterface"]["omittedTextNodesInArticleRegions"], 1)

    def test_reverse_coverage_detects_missing_text_links_and_wrong_table_cells(self):
        records = deepcopy(self.records)
        records.pop(3)
        records[2].pop("links")
        records[-2]["table"]["rows"][1]["cells"][2]["text"] = "Changed"
        result = check_coverage(self.soup, records, CONFIG)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["uncoveredTextNodes"]), 1)
        self.assertEqual(len(result["uncoveredStructuralElements"]), 1)
        self.assertEqual(len(result["uncoveredLinks"]), 1)
        self.assertEqual(result["tables"]["errors"][0]["row"], 2)

    def test_reverse_coverage_detects_duplicate_source_locations(self):
        records = [*self.records, self.records[1]]
        result = check_coverage(self.soup, records, CONFIG)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["inDomOrder"])
        self.assertEqual(len(result["duplicateTextNodes"]), 1)

    def test_reverse_coverage_detects_missing_nested_list_structure(self):
        raw = HTML.replace(b"<table>", b"<ul><li>Outer<ol><li>Inner</li></ol></li></ul><table>")
        soup, records = extract_html(raw, "TEST01", sha256(raw).hexdigest(), CONFIG)
        self.assertEqual(check_coverage(soup, records, CONFIG)["status"], "passed")
        listing = next(record for record in records if record["type"] == "list")
        listing["list"]["items"][0]["lists"].clear()
        result = check_coverage(soup, records, CONFIG)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["listStructureMismatches"], [listing["order"]])


class BQ01RegressionTests(unittest.TestCase):
    def test_original_records_and_readable_bytes(self):
        project = Path(__file__).resolve().parents[2]
        raw_path = project / "data/raw/care/BQ01_inlysu.html"
        if not raw_path.is_file():
            self.skipTest("The ignored BQ01 RAW snapshot is unavailable")
        source = next(row for row in json.loads((project / "data/sources.json").read_bytes())
                      if row["sourceId"] == "BQ01")
        raw = raw_path.read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), source["sha256"])
        config = json.loads((project / "pipelines/extraction/config.json").read_bytes())["sources"]["BQ01"]
        soup, records = extract_html(raw, "BQ01", source["sha256"], config)
        self.assertEqual(len(records), 34)
        validate_records(soup, records, source)
        with TemporaryDirectory() as directory:
            output = Path(directory)
            write_candidate(output, records)
            for name, baseline in {
                "extracted.jsonl": "2fbd5d1e9588591f43c45a4e6288a37d01714a46bfb99382cc9d735b74bcf3c2",
                "readable.md": "d1c029582a2cee87794ee1ea292855c6ff8c06968eb72dbde71335fc3bd53ff5",
            }.items():
                self.assertEqual(sha256((output / name).read_bytes()).hexdigest(), baseline)
