"""Normalize extracted records while retaining source text, structure and provenance."""

from collections import Counter
from copy import deepcopy
from pathlib import Path
import re
import unicodedata

from pipelines.extraction.html_extractor import ExtractionError, readable_markdown

from .common import (active_sources, check_unchanged, extraction_input, file_hash, jsonl,
                     read_json, read_rows, stage_source, write_summary)


VISIBLE_WRAP = re.compile(r"[A-Za-z]-[ \t]*\n[ \t]*[a-z]")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
STRUCTURES = ("table", "list", "chart", "figure", "links", "headingLevel", "figureImageBoundingBox")
FURNITURE = {"header", "footer", "label"}


def normalize(value):
    actions = []
    NFC = unicodedata.normalize("NFC", value)
    if NFC != value:
        actions.append("unicode_nfc")
    normalized = NFC.replace("\r\n", "\n").replace("\r", "\n")
    if normalized != NFC:
        actions.append("line_endings")
    no_discretionary = re.sub(r"\u00ad+[ \t]*\n[ \t]*(?=[a-z])", "", normalized).replace("\u00ad", "")
    if no_discretionary != normalized:
        actions.append("remove_discretionary_soft_hyphen")
    no_controls = CONTROL.sub(" ", no_discretionary)
    if no_controls != no_discretionary:
        actions.append("format_control_to_space")
    # Preserve boundaries at zero-width spaces between visible characters.
    no_invisible = re.sub(r"(?<=\S)\u200b+(?=\S)", " ", no_controls)
    no_invisible = no_invisible.replace("\u200b", "").replace("\ufeff", "")
    if no_invisible != no_controls:
        actions.append("normalize_invisible_spacing")
    spaced = re.sub(r"[^\S\n]+", " ", no_invisible)
    spaced = "\n".join(line.strip() for line in spaced.split("\n"))
    spaced = re.sub(r"\n{3,}", "\n\n", spaced).strip()
    if spaced != no_invisible:
        actions.append("normalize_whitespace")
    return spaced, actions


def normalize_field(value, field, changes, *, retain_original=False):
    cleaned, actions = normalize(value)
    for code in actions:
        change = {"field": field, "action": code}
        if retain_original:
            change["originalValue"] = value
        changes.append(change)
    return cleaned


def clean_list(value, path, changes):
    for index, item in enumerate(value["items"]):
        field = f"{path}.items[{index}]"
        if isinstance(item, str):
            value["items"][index] = normalize_field(item, field, changes, retain_original=True)
        else:
            item["text"] = normalize_field(item["text"], f"{field}.text", changes, retain_original=True)
            for child_index, child in enumerate(item.get("lists", [])):
                clean_list(child, f"{field}.lists[{child_index}]", changes)


def clean_structures(structures, changes):
    if "list" in structures:
        clean_list(structures["list"], "list", changes)
    if "table" in structures:
        table = structures["table"]
        if table.get("caption"):
            table["caption"] = normalize_field(table["caption"], "table.caption", changes, retain_original=True)
        for row_no, row in enumerate(table["rows"]):
            for col_no, cell in enumerate(row["cells"]):
                field = f"table.rows[{row_no}].cells[{col_no}].text"
                cell["text"] = normalize_field(cell["text"], field, changes, retain_original=True)
    for index, link in enumerate(structures.get("links", [])):
        field = f"links[{index}].text"
        link["text"] = normalize_field(link["text"], field, changes, retain_original=True)
    for index, label in enumerate(structures.get("chart", {}).get("labels", [])):
        field = f"chart.labels[{index}].text"
        label["text"] = normalize_field(label["text"], field, changes, retain_original=True)


def apply_visual_reading(record, cleaned, structures, changes, evidence):
    """Apply only a previously verified visual reading with the evidence asset intact."""
    chart = structures.get("chart", {})
    for reading in chart.get("verifiedVisualReadings", []):
        old, new, bbox = reading["layerText"], reading["visualText"], reading["bbox"]
        if chart.get("evidence") not in evidence:
            raise ExtractionError(f"Visual correction evidence is missing: {record['recordId']}")
        labels = chart["labels"]
        matches = [index for index, label in enumerate(labels) if label["text"] == old
                   and bbox[0] <= (label["boundingBox"][0] + label["boundingBox"][2]) / 2 <= bbox[2]
                   and bbox[1] <= (label["boundingBox"][1] + label["boundingBox"][3]) / 2 <= bbox[3]]
        lines = cleaned.split("\n")
        if len(matches) != 1 or lines.count(old) != 1:
            raise ExtractionError(f"Ambiguous visually verified correction: {record['recordId']}")
        labels[matches[0]]["text"] = new
        lines[lines.index(old)] = new
        cleaned = "\n".join(lines)
        changes.append({"field": f"cleanedText;chart.labels[{matches[0]}].text",
                        "action": "verified_visual_glyph", "originalValue": old, "correctedValue": new,
                        "boundingBox": bbox, "evidence": evidence[chart["evidence"]]})
    return cleaned


def flag_outcomes(flags, cleaned, changes):
    dispositions = {}
    for flag in flags:
        if flag == "text_layer_control_character":
            result = "normalized" if not CONTROL.search(cleaned) else "needs_review"
        elif flag == "source_word_wrap":
            result = "retained_visible_wrap" if VISIBLE_WRAP.search(cleaned) else "normalized_or_no_visible_wrap"
        elif flag == "suspected_fraction_glyph":
            result = "verified_visual_correction" if any(
                entry["action"] == "verified_visual_glyph" for entry in changes
            ) else "needs_review"
        elif flag == "requires_original_visual":
            result = "needs_visual_context"
        else:
            result = "needs_review"
        dispositions[flag] = result
    return dispositions


def clean_records(rows, source, evidence):
    cleaned_rows, seen = [], {}
    for record in rows:
        changes = []
        original = record["text"]
        text = normalize_field(original, "cleanedText", changes)
        headings = [normalize_field(heading, f"headingPath[{i}]", changes, retain_original=True)
                    for i, heading in enumerate(record["headingPath"])]
        structures = deepcopy({key: record[key] for key in STRUCTURES if key in record})
        clean_structures(structures, changes)
        text = apply_visual_reading(record, text, structures, changes, evidence)
        is_layout = record["type"] in FURNITURE or (
            source["sourceId"] == "KT05" and ("Table of Contents" in headings or record["order"] in {6, 7})
        )
        outcomes = flag_outcomes(record["flags"], text, changes)
        if is_layout:
            text = ""
            changes.append({"field": "cleanedText", "action": "suppress_document_furniture"})
        flags = list(record["flags"])
        if any(result in {"needs_review", "needs_visual_context", "retained_visible_wrap"} for result in outcomes.values()):
            flags.append("needs_source_review")
        key = (record["type"], text)
        duplicate = seen.get(key) if text else None
        row = {
            "recordId": record["recordId"], "parentRecordIds": [record["recordId"]],
            "sourceId": source["sourceId"], "topics": source["topics"], "type": record["type"],
            "order": record["order"], "headingPath": headings, "originalText": original, "cleanedText": text,
            "location": record["location"], "occurrences": [{"recordId": record["recordId"], "location": record["location"]}],
            "cleaningActions": changes, "flags": flags, "extractionFlagDispositions": outcomes,
            "reviewStatus": "needs_source_review" if "needs_source_review" in flags else "unreviewed",
            "extractionMethod": record["extractionMethod"], **structures,
        }
        if duplicate:
            row["duplicateCandidate"] = {
                "recordId": duplicate["recordId"], "location": duplicate["location"],
                "sameHeadingPath": headings == duplicate["headingPath"],
            }
        elif text:
            seen[key] = row
        cleaned_rows.append(row)
    return cleaned_rows


def render(rows, *, scoped_tables=False):
    parts = []
    previous = None
    for row in rows:
        text = row["cleanedText"]
        if not text:
            continue
        heading = row["headingPath"]
        if heading != previous:
            parts.append("### " + " › ".join(heading) if heading else "### " + row["sourceId"])
            previous = heading
        if row["type"] == "table":
            table = row["table"]
            if scoped_tables:
                table = deepcopy(table)
                scope = row["scope"]
                allowed_rows = scope.get("tableRows", range(1, len(table["rows"]) + 1))
                table["rows"] = [line for index, line in enumerate(table["rows"], 1) if index in allowed_rows]
                if allowed_columns := scope.get("tableColumns"):
                    for line in table["rows"]:
                        line["cells"] = [cell for index, cell in enumerate(line["cells"], 1)
                                         if index in allowed_columns]
            text = readable_markdown([{"type": "table", "text": text, "table": table}]).strip()
        parts.append(text)
    return ("\n\n".join(parts) + "\n").encode("utf-8")


def validate_cleaned(original, rows):
    if len(original) != len(rows):
        raise ExtractionError("Cleaning must account for every extraction record")
    for raw, clean in zip(original, rows, strict=True):
        if (clean["parentRecordIds"] != [raw["recordId"]] or clean["location"] != raw["location"]
                or clean["type"] != raw["type"] or clean["originalText"] != raw["text"]):
            raise ExtractionError(f"Cleaning lost provenance: {raw['recordId']}")
        if "table" in raw:
            expected = [tuple({k: v for k, v in cell.items() if k != "text"} for cell in row["cells"])
                        for row in raw["table"]["rows"]]
            actual = [tuple({k: v for k, v in cell.items() if k != "text"} for cell in row["cells"])
                      for row in clean["table"]["rows"]]
            if expected != actual:
                raise ExtractionError(f"Cleaning changed the cell geometry: {raw['recordId']}")
        if raw["text"] and not clean["cleanedText"] and raw["text"].strip("\u200b\ufeff\u00ad \n\t\r"):
            if not any(item["action"] == "suppress_document_furniture" for item in clean["cleaningActions"]):
                raise ExtractionError(f"Cleaning lost all text: {raw['recordId']}")


def verified_evidence(project, source, rows):
    if not any(row.get("chart", {}).get("verifiedVisualReadings") for row in rows):
        return {}
    published = read_json(project / "artifacts/extraction/pdf_extraction_summary.json")
    entries = published["sources"][source["sourceId"]]["evidence"]
    evidence = {}
    root = project / "artifacts/extraction/pdf_evidence"
    for entry in entries:
        file = project / entry["file"]
        if not file.resolve().is_relative_to(root) or file_hash(file) != entry["sha256"]:
            raise ExtractionError(f"Visual evidence does not match published hash: {source['sourceId']}")
        evidence[file.name] = {"file": entry["file"], "sha256": entry["sha256"], "pdfPage": entry["pdfPage"]}
    return evidence


def clean_source(project, source):
    def build():
        original, inputs, raw_path = extraction_input(project, source)
        rows = clean_records(original, source, verified_evidence(project, source, original))
        validate_cleaned(original, rows)
        data = jsonl(rows)
        if read_rows(data) != rows:
            raise ExtractionError("Cleaned JSONL failed round-trip verification")
        flags = Counter(flag for row in original for flag in row["flags"])
        dispositions = Counter(f"{flag}:{outcome}" for row in rows
                               for flag, outcome in row["extractionFlagDispositions"].items())
        predecessor = read_json(project / "artifacts/extraction" / f"{source['sourceId']}_quality_report.json")
        if source["format"] == "pdf":
            if flags != Counter(predecessor["warnings"]) or sum(flags.values()) != sum(dispositions.values()):
                raise ExtractionError("PDF extraction flags were lost during cleaning")
        check_unchanged(project, source["sourceId"], raw_path, inputs)
        return {"cleaned.jsonl": data, "readable.md": render(rows)}, {
            "sourceId": source["sourceId"], "format": source["format"], "status": "passed",
            "inputRecords": len(original), "outputRecords": len(rows),
            "layoutSuppressedRecords": sum(bool(row["originalText"]) and not row["cleanedText"] for row in rows),
            "duplicateCandidates": sum("duplicateCandidate" in row for row in rows),
            "actions": dict(sorted(Counter(change["action"] for row in rows for change in row["cleaningActions"]).items())),
            "extractionFlags": dict(sorted(flags.items())), "flagDispositions": dict(sorted(dispositions.items())),
            "htmlExtractionWarnings": predecessor["warnings"] if source["format"] == "html" else [],
            "checks": {"rawAndExtractionUnchanged": True, "allRecordsAccountedFor": True,
                       "tableGeometryPreserved": True, "jsonlRoundTrip": True},
            "inputs": inputs,
        }
    return stage_source(project, source, "cleaning", "cleaned", build)


def run_cleaning(project):
    reports = {source["sourceId"]: clean_source(project, source) for source in active_sources(project)}
    pdf_flags, dispositions = Counter(), Counter()
    for report in reports.values():
        if report["format"] == "pdf":
            pdf_flags.update(report["extractionFlags"])
            dispositions.update(report["flagDispositions"])
    summary = {
        "status": "passed", "sourceCount": len(reports),
        "inputRecords": sum(report["inputRecords"] for report in reports.values()),
        "outputRecords": sum(report["outputRecords"] for report in reports.values()),
        "pdfFlagOccurrences": sum(pdf_flags.values()),
        "pdfFlagCounts": dict(sorted(pdf_flags.items())), "pdfFlagDispositions": dict(sorted(dispositions.items())),
        "htmlWarnings": {key: report["htmlExtractionWarnings"] for key, report in reports.items()
                         if report["htmlExtractionWarnings"]},
        "sources": reports,
    }
    write_summary(project, "cleaning", summary)
    return summary


if __name__ == "__main__":
    result = run_cleaning(Path(__file__).resolve().parents[2])
    print(f"Cleaning: {result['sourceCount']} sources, {result['outputRecords']} records")
