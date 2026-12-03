"""Command-line entry point and publication of verified extraction outputs."""

import argparse
from collections import Counter
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import sys
from uuid import uuid4

from .html_extractor import EXCLUDE, PARSER, ExtractionError, extract_html, readable_markdown, validate_records
from .quality import check_article_tables, check_coverage


RESULT_FILES = ("extracted.jsonl", "readable.md", "manifest.json")


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def checked_source(project, source_id, expected_format="html"):
    registry = json.loads((project / "data/sources.json").read_text(encoding="utf-8"))
    matches = [source for source in registry if source["sourceId"] == source_id]
    if len(matches) != 1:
        raise ExtractionError(f"{source_id} must have exactly one entry in data/sources.json")
    source = matches[0]
    relative = Path(source["file"])
    path = (project / relative).resolve()
    raw_root = (project / "data/raw").resolve()
    if relative.is_absolute() or not path.is_relative_to(raw_root) or not raw_root.is_relative_to(project):
        raise ExtractionError("Source file must be under project data/raw")
    extensions = {"html": {".html", ".htm"}, "pdf": {".pdf"}}
    if source["format"] != expected_format or path.suffix.lower() not in extensions[expected_format]:
        raise ExtractionError(f"Configured source does not match local {expected_format.upper()} format")
    if not path.is_file():
        raise ExtractionError(f"Missing RAW file: {source['file']}")
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    if digest != source["sha256"]:
        raise ExtractionError("RAW SHA-256 does not match data/sources.json")
    return source, path, raw, digest


def write_candidate(candidate, records, renderer=readable_markdown):
    jsonl = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records).encode("utf-8")
    for name, content in {"extracted.jsonl": jsonl, "readable.md": renderer(records).encode("utf-8")}.items():
        (candidate / name).write_bytes(content)


def verified_output_hashes(candidate, records):
    outputs = {name: (candidate / name).read_bytes() for name in RESULT_FILES[:2]}
    if [json.loads(line) for line in outputs["extracted.jsonl"].decode("utf-8").split("\n") if line] != records:
        raise ExtractionError("JSONL round trip changed the records")
    return {name: {"sha256": sha256(content).hexdigest(), "bytes": len(content)}
            for name, content in outputs.items()}


def stage_outputs(candidate, source, config, digest, records, counts, encoding, coverage, article_checks):
    outputs = verified_output_hashes(candidate, records)
    warnings = []
    if coverage["repeatedTextAtDistinctLocations"]:
        warnings.append("repeated_text_at_distinct_raw_locations")
    if any("\u200b" in record["text"] for record in records):
        warnings.append("zero_width_spaces_in_raw_text")
    summary = {
        "sourceId": source["sourceId"],
        "rawSha256": digest,
        "recordCount": len(records),
        "counts": counts,
        "linkCount": sum(len(record.get("links", [])) for record in records),
        "warnings": warnings,
        "validationStatus": "passed",
    }
    manifest = {
        **summary,
        "tool": {
            "name": "ceramic-shop-html-extractor",
            "version": "1.1.0",
            "python": ".".join(map(str, sys.version_info[:3])),
            "parser": PARSER,
            "beautifulsoup4": version("beautifulsoup4"),
            "soupsieve": version("soupsieve"),
        },
        "encoding": encoding,
        "configuration": {**config, "defaultExcludeSelector": EXCLUDE},
        "outputs": outputs,
    }
    output_report = {
        **summary,
        "automaticChecks": {
            "rawSha256MatchesRegistry": True,
            "rawSha256UnchangedDuringExtraction": True,
            "registeredTitleMatches": True,
            "uniqueRecordIdsAndLocationsInDomOrder": True,
            "allRecordAndLinkSelectorsResolve": True,
            "noUnicodeReplacementCharacterInText": True,
            "jsonlRoundTrip": True,
            "rawToRecordCoverage": True,
            "rawTableCellsMatch": True,
        },
        "manualContentReview": "See docs/document-extraction.md for article-boundary and sample review.",
        "coverage": coverage,
        "articleTableChecks": article_checks,
        "outputs": manifest["outputs"],
    }
    (candidate / "manifest.json").write_bytes(json_bytes(manifest))
    return output_report


def stage_pdf_outputs(candidate, source, config, digest, records, counts, pages):
    outputs = verified_output_hashes(candidate, records)
    warnings = Counter()
    for page in pages:
        warnings.update(page["warnings"])
    summary = {
        "sourceId": source["sourceId"],
        "rawSha256": digest,
        "recordCount": len(records),
        "counts": counts,
        "tableCount": counts.get("table", 0),
        "chartCount": counts.get("chart", 0),
        "selectedPages": [page["pdfPage"] for page in pages],
        "processedPages": [page["pdfPage"] for page in pages if page["status"] == "passed"],
        "pagesWithErrors": [page["pdfPage"] for page in pages if page["status"] == "error"],
        "pagesWithWarnings": [page["pdfPage"] for page in pages if page["warnings"]],
        "warnings": dict(sorted(warnings.items())),
        "validationStatus": "passed",
    }
    manifest = {
        **summary,
        "tool": {
            "name": "ceramic-shop-pdf-extractor", "version": "1.0.0",
            "python": ".".join(map(str, sys.version_info[:3])),
            "pymupdf": version("PyMuPDF"),
        },
        "configuration": config,
        "outputs": outputs,
    }
    report = {
        **summary,
        "automaticChecks": {
            "rawSha256MatchesRegistry": True, "rawSha256UnchangedDuringExtraction": True,
            "allSelectedPagesHaveText": True, "selectedPageTextLineCoverage": True,
            "recordIdsUniqueAndPageLocatorsValid": True, "jsonlRoundTrip": True,
            "tableCellsMatchTextLineCentres": True if counts.get("table") else None,
        },
        "pageDiagnostics": pages,
        "tables": [
            {"recordId": rec["recordId"], "location": {key: rec["location"][key]
                                                      for key in ("pdfPage", "printedPage", "boundingBox")},
             "rows": rec["table"]["rowCount"], "columns": rec["table"]["columnCount"],
             "mergedCells": sum(cell["rowSpan"] != "1" or cell["colSpan"] != "1"
                                for row in rec["table"]["rows"] for cell in row["cells"]),
             "evidence": rec["table"].get("evidence")}
            for rec in records if rec["type"] == "table"
        ],
        "visualReadings": [
            {"recordId": rec["recordId"], "location": {key: rec["location"][key]
                                                      for key in ("pdfPage", "printedPage", "boundingBox")},
             "evidence": rec["chart"]["evidence"], "readings": rec["chart"]["verifiedVisualReadings"]}
            for rec in records if rec["type"] == "chart"
        ],
        "manualContentReview": "See docs/document-extraction.md for visual table and reading-order checks.",
        "outputs": outputs,
    }
    (candidate / "manifest.json").write_bytes(json_bytes(manifest))
    return report


def publish(project, source_id, run_dir, candidate, staged_report, *,
            stage="extraction", output_folder="extracted", filenames=RESULT_FILES):
    target = project / "data/processed" / output_folder / source_id
    report = project / "artifacts" / stage / f"{source_id}_quality_report.json"
    previous = run_dir / "previous_valid"
    for path in (target, report, previous, candidate, staged_report):
        if not path.resolve().is_relative_to(project):
            raise ExtractionError(f"Output path is outside the project: {path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    report.parent.mkdir(parents=True, exist_ok=True)
    lock = run_dir.parent / ".publish-lock"
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise ExtractionError(f"Another publication owns the lock: {lock}") from exc
    saved_previous = promoted = False
    try:
        same = target.is_dir() and all(
            (target / name).is_file() and (target / name).read_bytes() == (candidate / name).read_bytes()
            for name in filenames
        )
        if not same:
            if target.exists():
                target.rename(previous)
                saved_previous = True
            candidate.rename(target)
            promoted = True
        staged_report.replace(report)
    except OSError:
        if promoted:
            target.rename(candidate)
        if saved_previous:
            previous.rename(target)
        raise
    finally:
        lock.rmdir()

    if same:
        for name in filenames:
            (candidate / name).unlink()
        candidate.rmdir()
    if not saved_previous:
        run_dir.rmdir()


def run_extraction(project, source_id):
    """Run a configured extraction and retain any rejected output in its run directory."""
    if not re.fullmatch(r"[A-Z][A-Z0-9_-]*", source_id):
        raise ExtractionError("Invalid source ID")
    project = project.resolve()
    run_id = uuid4().hex
    run_dir = project / "archive/data/extraction" / source_id / run_id
    if not run_dir.resolve().is_relative_to(project):
        raise ExtractionError("Archive path is outside the project")
    run_dir.mkdir(parents=True)
    config = None
    digest = None
    coverage = None
    article_checks = {}
    pdf_pages = None
    try:
        configuration = json.loads((project / "pipelines/extraction/config.json").read_text(encoding="utf-8"))
        config = configuration["sources"].get(source_id)
        source_format = "html"
        if config is None:
            pdf_config = project / "pipelines/extraction/pdf_config.json"
            if pdf_config.is_file():
                config = json.loads(pdf_config.read_bytes())["pdfSources"].get(source_id)
            source_format = "pdf"
        if config is None:
            raise ExtractionError(f"No extraction configuration for {source_id}")
        source, raw_path, raw, digest = checked_source(project, source_id, source_format)
        candidate = run_dir / "candidate"
        candidate.mkdir()
        if source_format == "pdf":
            from .pdf_extractor import extract_pdf, pdf_markdown, validate_pdf_records

            records, pdf_pages = extract_pdf(raw, source_id, digest, config)
            if any(page["status"] != "passed" for page in pdf_pages):
                write_candidate(candidate, records, pdf_markdown)
                raise ExtractionError("One or more selected PDF pages failed validation")
            counts = validate_pdf_records(records, pdf_pages, source_id, config)
            write_candidate(candidate, records, pdf_markdown)
            report = stage_pdf_outputs(candidate, source, config, digest, records, counts, pdf_pages)
        else:
            soup, records = extract_html(raw, source_id, digest, config)
            write_candidate(candidate, records)
            counts = validate_records(soup, records, source)
            coverage = check_coverage(soup, records, config)
            article_checks = check_article_tables(source_id, records)
            if coverage["status"] != "passed" or not all(article_checks.values()):
                raise ExtractionError("RAW-to-record coverage or article table checks failed")
            report = stage_outputs(candidate, source, config, digest, records, counts, soup.original_encoding,
                                   coverage, article_checks)
        if sha256(raw_path.read_bytes()).hexdigest() != digest:
            raise ExtractionError("RAW changed during extraction")
        staged_report = run_dir / "quality_report.json"
        staged_report.write_bytes(json_bytes(report))
        publish(project, source_id, run_dir, candidate, staged_report)
        return report
    except Exception as exc:
        (run_dir / "failure.json").write_bytes(json_bytes({
            "runId": run_id,
            "sourceId": source_id,
            "rawSha256": digest,
            "configuration": config,
            "coverage": coverage,
            "articleTableChecks": article_checks,
            "pdfPages": pdf_pages,
            "validationStatus": "failed",
            "errorType": type(exc).__name__,
            "reason": str(exc),
        }))
        raise ExtractionError(f"{exc} (run details: {run_dir})") from exc


def main():
    parser = argparse.ArgumentParser(description="Extract a configured local HTML or PDF source.")
    parser.add_argument("--source-id", required=True)
    args = parser.parse_args()
    try:
        report = run_extraction(Path(__file__).resolve().parents[2], args.source_id)
    except ExtractionError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{report['sourceId']}: {report['recordCount']} blocks, {report['validationStatus']}")


if __name__ == "__main__":
    main()
