"""Text-layer PDF extraction with source-specific page layout and provenance."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
import re

import pymupdf

from .html_extractor import ExtractionError


TEXT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES & ~pymupdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
BULLET = re.compile(r"^(?:[•✓▪]|[a-z0-9]{1,2}[.)])(?:\s|\x07|$)")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
ODD_GLYPH = re.compile(r"[\ufffd\ue000-\uf8ff]")
FRACTION = re.compile(r'(?<![A-Za-z])\d*[G-L](?=["”])')
WRAPPED_WORD = re.compile(r"[A-Za-z][\u00ad-]\s*\n[a-z]")
IMAGE_REFERENCE = re.compile(r"\bFig(?:ure)?\.?\s*\d", re.I)


@dataclass(frozen=True)
class PdfLine:
    block: int
    index: int
    text: str
    bbox: tuple
    size: float
    font: str

    @property
    def key(self):
        return self.block, self.index


@dataclass
class Entry:
    kind: str
    bbox: tuple
    lines: list = field(default_factory=list)
    level: int = 0
    method: str = "pymupdf_text_layer"
    fields: dict = field(default_factory=dict)


def box_values(rect):
    return [round(value, 3) for value in rect]


def line_location(line):
    return {"rawBlockIndex": line.block, "rawLineIndex": line.index, "boundingBox": box_values(line.bbox)}


def enclosing(lines):
    bounds = pymupdf.Rect(lines[0].bbox)
    for line in lines[1:]:
        bounds |= pymupdf.Rect(line.bbox)
    return tuple(bounds)


def in_region(bbox, region):
    x0, y0, x1, y1 = bbox
    return pymupdf.Rect(region).contains(pymupdf.Point((x0 + x1) / 2, (y0 + y1) / 2))


def page_lines(page):
    lines = []
    for block in page.get_text("dict", flags=TEXT_FLAGS)["blocks"]:
        for index, line in enumerate(block.get("lines", [])):
            spans = [span for span in line["spans"] if span["text"].strip()]
            text = "".join(span["text"] for span in line["spans"]).strip()
            if spans and text:
                lead = spans[0]
                lines.append(PdfLine(block["number"], index, text, tuple(line["bbox"]), lead["size"], lead["font"]))
    return lines


def selected_pages(config, page_count):
    if config.get("expectedPageCount", page_count) != page_count:
        raise ExtractionError(f"Unexpected PDF page count: {page_count}")
    pages = []
    for first, last in config["pages"]:
        if not 1 <= first <= last <= page_count:
            raise ExtractionError(f"PDF page range outside the document: {first}–{last}")
        pages.extend(range(first, last + 1))
    if not pages or pages != sorted(set(pages)):
        raise ExtractionError("PDF page ranges must be nonempty, unique and in document order")
    return pages


def printed_page(lines, page_no, height, config):
    if "printedPageOffset" not in config:
        return None
    expected = page_no + config["printedPageOffset"]
    if expected <= 0:
        return None
    for line in lines:
        if line.bbox[1] < height * .91:
            continue
        if re.search(r"(?:^|\|\s*)(\d+)\s*$", line.text) and int(line.text.rsplit("|", 1)[-1]) == expected:
            return expected
    return None


def line_role(line, page_no, page_height, config):
    profile = config.get("layout")
    if line.bbox[1] > page_height * .92:
        return "footer", 0
    if profile == "handbook":
        if page_no in config.get("chapterTitlePages", []) and line.size >= 29:
            return "heading", 1 if page_no == 1 else 2
        if page_no == 2:
            return "list", 0
        if re.match(r"Chapter \d+$", line.text):
            return "label", 0
        if line.bbox[1] < 72 and "• Chapter" in line.text:
            return "header", 0
        if line.text.startswith("Figure ") or line.size <= 8.2 and line.font.startswith("StoneSans-Semibold"):
            return "caption", 0
        if line.font.startswith("StoneSans-Semibold") and "Italic" not in line.font and 11.5 <= line.size <= 18:
            return "heading", 3 if line.size > 14 else 4
    elif profile == "hong_kong":
        if line.bbox[1] < 72:
            return "header", 0
        if line.font.endswith("-Bold") and line.size >= 9.8:
            return "heading", 2 if line.bbox[1] < 122 else 3
    elif line.size >= config.get("headingMinSize", 14):
        return "heading", 1
    return ("list", 0) if BULLET.match(line.text) else ("paragraph", 0)


def text_entries(lines, page_no, page_height, config):
    """Split mixed PDF blocks at typographic headings and list markers."""
    entries = []
    for line in lines:
        kind, level = line_role(line, page_no, page_height, config)
        previous = entries[-1] if entries else None
        if previous and previous.lines[-1].block == line.block:
            if previous.kind == "list" and kind == "paragraph":
                kind = "list"
            if previous.kind == kind and previous.level == level:
                previous.lines.append(line)
                previous.bbox = enclosing(previous.lines)
                continue
        entries.append(Entry(kind, line.bbox, [line], level))
    return entries


def page_order(entries, page_no, config):
    """Keep body columns intact, placing running headers and footers at the edges."""
    heads = [entry for entry in entries if entry.kind == "header"]
    feet = [entry for entry in entries if entry.kind == "footer"]
    body = [entry for entry in entries if entry.kind not in {"header", "footer"}]
    breaks = []
    if config.get("layout") == "handbook" and page_no not in config.get("singleColumnPages", []):
        breaks = config.get("columnBreaksByPage", {}).get(str(page_no), [223, 391])
    body.sort(key=lambda entry: (sum(entry.bbox[0] >= cut for cut in breaks), entry.bbox[1], entry.bbox[0]))

    # The chapter 4 title spans two PDF blocks. Keep a single chapter in headingPath.
    combined = []
    for entry in body:
        previous = combined[-1] if combined else None
        if (previous and entry.kind == previous.kind == "heading" and entry.level == previous.level == 2
                and page_no in config.get("chapterTitlePages", []) and entry.bbox[1] < 105):
            previous.lines.extend(entry.lines)
            previous.bbox = enclosing(previous.lines)
        elif (previous and page_no == 45 and previous.kind == "list" and entry.kind == "paragraph"
              and entry.bbox[0] >= previous.bbox[0] + 20 and 0 <= entry.bbox[1] - previous.bbox[3] < 9):
            previous.lines.extend(entry.lines)
            previous.bbox = enclosing(previous.lines)
        else:
            combined.append(entry)
    return heads, combined, feet


def extract_table(page, lines, spec):
    clip = pymupdf.Rect(spec["clip"]) if "clip" in spec else page.rect
    tables = page.find_tables(clip=clip, strategy="lines_strict").tables
    if spec and len(tables) != 1:
        raise ExtractionError(f"Expected one PDF table, found {len(tables)}")
    entries = []
    for table in tables:
        if spec and (table.row_count, table.col_count) != (spec["rows"], spec["columns"]):
            raise ExtractionError(f"Unexpected table shape: {table.row_count} × {table.col_count}")
        rows, seen = [], set()
        x_edges = sorted({round(x, 2) for cell in table.cells for x in (cell[0], cell[2])})
        y_edges = sorted({round(y, 2) for cell in table.cells for y in (cell[1], cell[3])})
        for row_no, (row, values) in enumerate(zip(table.rows, table.extract(), strict=True), 1):
            cells = []
            for col_no, (bbox, raw_text) in enumerate(zip(row.cells, values, strict=True), 1):
                if bbox is None or bbox in seen:
                    continue
                seen.add(bbox)
                text = raw_text or ""
                cell_lines = [line for line in lines if in_region(line.bbox, bbox)]
                cell_lines.sort(key=lambda line: (line.bbox[1], line.bbox[0]))
                raw_box = "".join(line.text for line in cell_lines)
                if re.sub(r"\s+", "", raw_box) != re.sub(r"\s+", "", text):
                    raise ExtractionError(f"Table cell text disagrees with RAW at row {row_no}, column {col_no}")
                cells.append({
                    "type": "header" if row_no == 1 or spec and col_no == 1 else "data",
                    "text": text,
                    "row": row_no, "column": col_no,
                    "rowSpan": str(sum(round(bbox[1], 2) <= y < round(bbox[3], 2) for y in y_edges)),
                    "colSpan": str(sum(round(bbox[0], 2) <= x < round(bbox[2], 2) for x in x_edges)),
                    "boundingBox": box_values(bbox),
                })
            rows.append({"isHeader": row_no == 1, "section": None, "cells": cells})
        selected = [line for line in lines if in_region(line.bbox, table.bbox)]
        compare = lambda text: Counter(char for char in text if not char.isspace())
        if compare("".join(line.text for line in selected)) != compare(
            "".join(cell["text"] for row in rows for cell in row["cells"])
        ):
            raise ExtractionError("PDF table omits or duplicates characters from its RAW region")
        field = {"caption": None, "rows": rows, "rowCount": table.row_count, "columnCount": table.col_count}
        if spec:
            title = next(line for line in lines if line.text.casefold() == "colours and feng shui")
            field.update({
                "caption": title.text,
                "captionKind": "section_heading",
                "captionLocation": line_location(title),
                "citedInLead": "Rossbach, Lin, 1994",
                "referencePdfPage": spec["referencePage"],
                "evidence": spec["evidence"],
            })
        entries.append(Entry("table", tuple(table.bbox), selected, method="pymupdf_ruled_grid", fields={"table": field}))
    return entries


def figure_panel(panel, lines, images):
    rows = []
    for bbox in sorted((bbox for bbox in images if in_region(bbox, panel)), key=lambda box: box[1]):
        if not rows or bbox[1] - rows[-1][0][1] > 8:
            rows.append([])
        rows[-1].append(bbox)
    group = [bbox for row in rows for bbox in sorted(row, key=lambda box: box[0])]
    captions = defaultdict(list)
    for line in lines:
        x, y = line.bbox[:2]
        candidates = [i for i, b in enumerate(group) if b[0] - 8 <= x < b[2] and b[3] - 5 <= y]
        key = max(candidates, key=lambda i: group[i][3]) if candidates else -1
        captions[key].append(line)
    entries = []
    if captions[-1]:
        heads = sorted(captions[-1], key=lambda l: (l.bbox[1], l.bbox[0]))
        entries.append(Entry("caption", enclosing(heads), heads))
    entries.append(Entry("figure", tuple(panel), fields={"figure": {"images": [box_values(bbox) for bbox in group]}}))
    for index in range(len(group)):
        if group_lines := captions[index]:
            group_lines.sort(key=lambda l: (l.bbox[1], l.bbox[0]))
            entries.append(Entry("caption", enclosing(group_lines), group_lines,
                                 fields={"figureImageBoundingBox": box_values(group[index])}))
    return entries


def chart_entry(spec, lines):
    labels = sorted(lines, key=lambda line: (round(line.bbox[1] / 3), line.bbox[0], line.bbox[1]))
    verified = spec.get("verifiedGlyph")
    if verified and not any(line.text == verified["layerText"] and in_region(line.bbox, verified["bbox"]) for line in lines):
        raise ExtractionError("The visually verified chart glyph no longer matches the RAW text layer")
    return Entry("chart", tuple(spec["bbox"]), labels, method="pymupdf_chart_region", fields={"chart": {
        "evidence": spec["evidence"],
        "labels": [{"text": line.text, **line_location(line)} for line in labels],
        "verifiedVisualReadings": [verified] if verified else [],
    }})


def extract_page(page, page_no, config):
    raw_lines = page_lines(page)
    if not raw_lines:
        return [], {"pdfPage": page_no, "status": "error", "errors": ["no_text_layer"], "warnings": []}
    regions = config.get("regionsByPage", {}).get(str(page_no), [tuple(page.rect)])
    lines = [line for line in raw_lines if any(in_region(line.bbox, region) for region in regions)]
    folio = printed_page(lines, page_no, page.rect.height, config)
    chart = config.get("chart", {})
    panels = config.get("figurePanels", {}).get(str(page_no), [])
    images = [tuple(info["bbox"]) for info in page.get_image_info() if any(in_region(info["bbox"], r) for r in regions)]
    table_spec = config.get("table", {})
    if page_no == table_spec.get("page"):
        tables = extract_table(page, lines, table_spec)
    elif "layout" not in config:
        tables = extract_table(page, lines, {})
    else:
        tables = []
    reserved = {line.key for entry in tables for line in entry.lines}
    illustrations = []
    for panel in panels:
        inside = [line for line in lines if in_region(line.bbox, panel)]
        illustrations.extend(figure_panel(panel, inside, images))
        reserved.update(line.key for line in inside)
    if page_no == chart.get("page"):
        inside = [line for line in lines if in_region(line.bbox, chart["bbox"])]
        illustrations.append(chart_entry(chart, inside))
        reserved.update(line.key for line in inside)
        panels = [*panels, chart["bbox"]]
    body = text_entries([line for line in lines if line.key not in reserved], page_no, page.rect.height, config)
    body.extend(tables)
    body.extend(Entry("figure", image, fields={"figure": {"images": [box_values(image)]}})
                for image in images if not any(in_region(image, panel) for panel in panels))
    heads, body, feet = page_order(body, page_no, config)
    if page_no in config.get("panelBeforeBodyPages", []):
        entries = [*heads, *illustrations, *body, *feet]
    else:
        entries = [*heads, *body, *illustrations, *feet]

    claimed = Counter(line.key for entry in entries for line in entry.lines)
    missing = [line_location(line) for line in lines if not claimed[line.key]]
    duplicated = [line_location(line) for line in lines if claimed[line.key] > 1]
    errors = []
    if not lines:
        errors.append("no_text_in_selected_region")
    if missing or duplicated:
        errors.append("text_line_coverage_mismatch")
    if "printedPageOffset" in config and page_no + config["printedPageOffset"] > 0 and folio is None:
        errors.append("printed_page_not_verified")
    return entries, {
        "pdfPage": page_no, "printedPage": folio,
        "pageBox": box_values(page.rect), "regions": [box_values(r) for r in regions],
        "rawTextLines": len(raw_lines), "selectedTextLines": len(lines), "coveredTextLines": len(claimed),
        "outsideSelectedRegions": len(raw_lines) - len(lines),
        "missingTextLines": missing, "duplicatedTextLines": duplicated, "imageCount": len(images),
        "status": "error" if errors else "passed", "errors": errors, "warnings": [],
    }


def record_text(entry):
    if entry.kind == "table":
        return "\n".join(" | ".join(cell["text"].replace("\n", " ") for cell in row["cells"])
                         for row in entry.fields["table"]["rows"])
    return "\n".join(line.text for line in entry.lines)


def entry_flags(entry, text, profile):
    flags = []
    if CONTROL.search(text):
        flags.append("text_layer_control_character")
    if ODD_GLYPH.search(text):
        flags.append("unmapped_or_private_glyph")
    if profile == "handbook" and (FRACTION.search(text) or "5H" in text and entry.kind == "chart"):
        flags.append("suspected_fraction_glyph")
    if WRAPPED_WORD.search(text) or "\u00ad" in text:
        flags.append("source_word_wrap")
    if entry.kind in {"figure", "chart", "caption"} or IMAGE_REFERENCE.search(text):
        flags.append("requires_original_visual")
    return flags


def extract_pdf(raw, source_id, digest, config):
    records, reports, heading_path = [], [], []
    with pymupdf.open(stream=raw, filetype="pdf") as document:
        page_numbers = selected_pages(config, len(document))
        for page_no in page_numbers:
            try:
                entries, info = extract_page(document[page_no - 1], page_no, config)
            except (ExtractionError, ValueError, RuntimeError) as exc:
                reports.append({"pdfPage": page_no, "status": "error", "errors": [str(exc)], "warnings": []})
                continue
            counts = Counter()
            for index, entry in enumerate(entries, 1):
                text = record_text(entry)
                if entry.level:
                    while heading_path and heading_path[-1][0] >= entry.level:
                        heading_path.pop()
                    heading_path.append((entry.level, " ".join(text.splitlines())))
                loc = {
                    "pdfPage": page_no, "printedPage": info["printedPage"], "blockIndex": index,
                    "boundingBox": box_values(entry.bbox), "textLocations": [line_location(line) for line in entry.lines],
                }
                identity = json.dumps([source_id, digest, page_no, entry.kind, loc["boundingBox"],
                                       [line.key for line in entry.lines], index])
                flags = entry_flags(entry, text, config.get("layout"))
                counts.update(flags)
                record = {
                    "recordId": f"{source_id}-{sha256(identity.encode()).hexdigest()[:24]}",
                    "sourceId": source_id, "type": entry.kind,
                    "headingPath": [heading for _, heading in heading_path],
                    "text": text, "order": len(records) + 1, "location": loc,
                    "extractionMethod": entry.method, "flags": flags,
                    "reviewStatus": "needs_review" if flags else "unreviewed",
                    **entry.fields,
                }
                if entry.level:
                    record["headingLevel"] = entry.level
                if entry.kind == "list":
                    record["list"] = {"items": [text] if page_no != 2 or config.get("layout") != "handbook"
                                      else [line.text for line in entry.lines]}
                records.append(record)
            info["warnings"] = dict(sorted(counts.items()))
            reports.append(info)
    return records, reports


def validate_pdf_records(records, reports, source_id, config):
    ids = set()
    indexes = Counter()
    by_page = {report["pdfPage"]: report for report in reports if report["status"] == "passed"}
    last_page = 0
    for order, record in enumerate(records, 1):
        loc = record["location"]
        page = loc["pdfPage"]
        report = by_page.get(page)
        if report is None:
            continue
        indexes[page] += 1
        page_box = pymupdf.Rect(report["pageBox"]) + (-.75, -.75, .75, .75)
        boxes = [loc["boundingBox"], *(part["boundingBox"] for part in loc["textLocations"])]
        if "table" in record:
            boxes.extend(cell["boundingBox"] for row in record["table"]["rows"] for cell in row["cells"])
        if (record["order"] != order or record["sourceId"] != source_id or record["recordId"] in ids
                or page < last_page or loc["blockIndex"] != indexes[page]
                or loc["printedPage"] != report["printedPage"]
                or not all(page_box.contains(pymupdf.Rect(bbox)) for bbox in boxes)):
            raise ExtractionError(f"Invalid PDF record/locator at order {order} (page {page})")
        ids.add(record["recordId"])
        last_page = page
    if indexes.keys() != by_page.keys():
        raise ExtractionError("A successful PDF page has no records")
    if (table := config.get("table")) and all(report["status"] == "passed" for report in reports):
        refs = [record for record in records if record["location"]["pdfPage"] == table["referencePage"]
                and table["referenceMatch"] in record["text"]]
        if len(refs) != 1:
            raise ExtractionError("Table reference is missing from the selected bibliography")
        for record in records:
            if record["type"] == "table":
                record["table"]["referenceRecordId"] = refs[0]["recordId"]
                record["table"]["referencePrintedPage"] = refs[0]["location"]["printedPage"]
    return dict(Counter(record["type"] for record in records))


def pdf_markdown(records):
    """Render a reading copy with explicit PDF and printed page labels."""
    from .html_extractor import readable_markdown

    blocks = []
    page = None
    for record in records:
        location = record["location"]
        if location["pdfPage"] != page:
            page = location["pdfPage"]
            printed = location["printedPage"]
            label = f" · printed page {printed}" if printed is not None else ""
            blocks.append(f"---\n\n**PDF page {page}{label}**")
        text = CONTROL.sub(lambda match: f"[U+{ord(match[0]):04X}]", record["text"])
        kind = record["type"]
        if kind == "heading":
            text = "#" * record["headingLevel"] + " " + text.replace("\n", " ")
        elif kind == "table":
            text = readable_markdown([record]).strip()
        elif kind == "figure":
            text = f"[See original figure on PDF page {page}, bbox {location['boundingBox']}.]"
        elif kind == "chart":
            visual = record["chart"]["verifiedVisualReadings"]
            note = "\n".join(f"- Layer {item['layerText']} → visible print {item['visualText']}"
                             for item in visual)
            text = f"[See original chart in {record['chart']['evidence']}.]\n\n{text}"
            if note:
                text += f"\n\nVerified visual reading\n\n{note}"
        blocks.append(text)
    return "\n\n".join(blocks) + "\n"
