"""Run both extraction batches and publish the document-level quality summary."""

import argparse
from collections import Counter
from hashlib import file_digest, sha256
import json
from pathlib import Path
import unittest

from .batch import result_hashes, run_batch
from .pdf_batch import atomic_write, run_pdf_batch
from .run import json_bytes


def read_json(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def capture_baseline(project, source_ids):
    sources = {}
    for source_id in source_ids:
        try:
            sources[source_id] = result_hashes(project, source_id)
        except FileNotFoundError:
            continue
    directory = project / "artifacts/extraction/pdf_evidence"
    evidence = {path.relative_to(project).as_posix(): digest(path) for path in sorted(directory.glob("*.png"))}
    return {"sources": sources, "evidence": evidence}


def compare_baseline(baseline, current, pdf_report_bytes):
    before, after = baseline["sources"], current["sources"]
    checked = {
        source_id: {
            "filesCompared": len(hashes),
            "changedFiles": sorted(name for name, sha in hashes.items() if after.get(source_id, {}).get(name) != sha),
        }
        for source_id, hashes in before.items()
    }
    changed_evidence = sorted(path for path, sha in baseline["evidence"].items()
                              if current["evidence"].get(path) != sha)
    expected_pdf_summary = baseline.get("pdfSummarySha256")
    pdf_summary_unchanged = expected_pdf_summary is None or sha256(pdf_report_bytes).hexdigest() == expected_pdf_summary
    return {
        "status": "passed" if pdf_summary_unchanged and not changed_evidence
        and all(not result["changedFiles"] for result in checked.values()) else "failed",
        "sourceCount": len(checked),
        "filesCompared": sum(result["filesCompared"] for result in checked.values()),
        "sources": checked,
        "evidenceCompared": len(baseline["evidence"]),
        "changedEvidence": changed_evidence,
        "pdfSummaryUnchanged": pdf_summary_unchanged if expected_pdf_summary is not None else None,
    }



def count_pdf_data_rows(project, source_id):
    output = project / "data/processed/extracted" / source_id / "extracted.jsonl"
    with output.open(encoding="utf-8") as file:
        records = (json.loads(line) for line in file)
        return sum(not row["isHeader"] for record in records if record["type"] == "table"
                   for row in record["table"]["rows"])


def combine_reports(project, registry, rejections, html, pdf, tests, regression):
    sources = {}
    for row in registry:
        source_id, source_format = row["sourceId"], row["format"]
        is_html = source_format == "html"
        result = (html if is_html else pdf)["sources"][source_id]
        quality = read_json(project / "artifacts/extraction" / f"{source_id}_quality_report.json")
        checks = quality["automaticChecks"]
        coverage = result["coverage"] if is_html else {
            "status": "passed" if checks["selectedPageTextLineCoverage"] else "failed",
            "selectedTextLines": result["selectedTextLines"],
            "coveredTextLines": result["coveredTextLines"],
        }
        entry = {
            "format": source_format,
            "status": result["status"],
            "recordCount": quality["recordCount"],
            "counts": quality["counts"],
            "tableCount": result["tableCount"],
            "dataRows": result["dataRows"] if is_html else count_pdf_data_rows(project, source_id),
            "coverage": coverage,
            "traceability": checks["allRecordAndLinkSelectorsResolve" if is_html else "recordIdsUniqueAndPageLocatorsValid"],
            "rawIntegrity": checks["rawSha256MatchesRegistry"] and checks["rawSha256UnchangedDuringExtraction"]
            and quality["rawSha256"] == row["sha256"],
            "rawSha256": quality["rawSha256"],
            "repeatability": result["repeatability"]["status"] if is_html else result["repeatability"],
            "warnings": result["warnings"],
            "errors": result["errors"],
            "outputSha256": result["outputSha256"],
        }
        if not is_html:
            entry["pdfPages"] = [{"pdfPage": page["pdfPage"], "printedPage": page["printedPage"]}
                                 for page in quality["pageDiagnostics"]]
        sources[source_id] = entry

    counts = Counter()
    for entry in sources.values():
        counts.update(entry["counts"])
    html_entries = [entry for entry in sources.values() if entry["format"] == "html"]
    pdf_entries = [entry for entry in sources.values() if entry["format"] == "pdf"]
    cover_html = [entry["coverage"] for entry in html_entries]
    cover_pdf = [entry["coverage"] for entry in pdf_entries]
    return {
        "status": "passed",
        "surveyedSources": len(sources) + len(rejections),
        "activeSources": len(sources),
        "rejectedSources": len(rejections),
        "rejections": rejections,
        "sourceCounts": {"html": len(html_entries), "pdf": len(pdf_entries)},
        "extractedSuccessfully": sum(entry["status"] == "passed" for entry in sources.values()),
        "recordCount": sum(counts.values()),
        "counts": dict(sorted(counts.items())),
        "tableCount": counts["table"],
        "dataRows": sum(entry["dataRows"] for entry in sources.values()),
        "chartCount": counts["chart"],
        "errors": html["errorCount"] + pdf["errorCount"],
        "warnings": {
            "htmlWarningCodes": sum(len(entry["warnings"]) for entry in html_entries),
            "pdfFlagOccurrences": sum(sum(entry["warnings"].values()) for entry in pdf_entries),
            "pdfPagesWithWarnings": sum(len(result["pagesWithWarnings"]) for result in pdf["sources"].values()),
        },
        "coverage": {
            "htmlDom": {
                "rawTextNodes": sum(entry["rawTextNodes"] for entry in cover_html),
                "coveredTextNodes": sum(entry["coveredTextNodes"] for entry in cover_html),
            },
            "pdfTextLayer": {
                "selectedTextLines": sum(entry["selectedTextLines"] for entry in cover_pdf),
                "coveredTextLines": sum(entry["coveredTextLines"] for entry in cover_pdf),
            },
        },
        "traceabilityPassedSources": sum(entry["traceability"] for entry in sources.values()),
        "rawIntegrityPassedSources": sum(entry["rawIntegrity"] for entry in sources.values()),
        "repeatabilityPassedSources": sum(entry["repeatability"] == "passed" for entry in sources.values()),
        "tests": tests,
        "regression": regression,
        "limitations": [
            "HTML coverage is measured within configured regions of the static DOM.",
            "PDF coverage is measured on the available text layer within selected pages and regions.",
            "PDF fractions, source word breaks, and image-dependent content still need visual review.",
            "Source claims, units of knowledge and downstream chunks were not evaluated.",
        ],
        "sources": sources,
    }


def main():
    parser = argparse.ArgumentParser(description="Verify and publish the full Document Extraction summary.")
    parser.add_argument("--baseline", type=Path, help="Existing file of pre-run output hashes for regression checks.")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[2]
    registry = read_json(project / "data/sources.json")
    rejections = read_json(project / "data/source_selection.json")["rejections"]
    source_ids = {row["sourceId"] for row in registry}
    configured_pdfs = read_json(project / "pipelines/extraction/pdf_config.json")["pdfSources"]
    if len(source_ids) != len(registry) or {row["format"] for row in registry} != {"html", "pdf"}:
        parser.exit(1, "Registry must contain unique HTML and PDF source IDs.\n")
    if set(configured_pdfs) != {row["sourceId"] for row in registry if row["format"] == "pdf"}:
        parser.exit(1, "PDF registry and configurations do not match.\n")
    if any(row["sourceId"] in source_ids or row["replacedBy"] not in source_ids
           or (project / "data/processed/extracted" / row["sourceId"]).exists() for row in rejections):
        parser.exit(1, "A rejected source is still in active use or its replacement is missing.\n")
    if args.baseline and args.baseline.resolve().is_relative_to(project / "archive"):
        parser.exit(1, "Baseline input must be outside archive.\n")
    baseline = read_json(args.baseline) if args.baseline else capture_baseline(project, sorted(source_ids))
    suite = unittest.defaultTestLoader.discover(str(project / "tests/extraction"))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    tests = {"passed": result.testsRun - len(result.skipped) - len(result.failures) - len(result.errors),
             "total": result.testsRun, "skipped": len(result.skipped),
             "failures": len(result.failures), "errors": len(result.errors)}
    if not result.wasSuccessful():
        return 1

    html, pdf = run_batch(project), run_pdf_batch(project)
    if html["status"] != "passed" or pdf["status"] != "passed":
        errors = [error for batch in (html, pdf) for entry in batch["sources"].values() for error in entry["errors"]]
        parser.exit(1, "Document Extraction failed. " + "\n".join(errors) + "\n")
    pdf_bytes = json_bytes(pdf)
    regression = compare_baseline(baseline, capture_baseline(project, sorted(source_ids)), pdf_bytes)
    if regression["status"] != "passed":
        parser.exit(1, "Regression detected. " + json.dumps(regression, ensure_ascii=False) + "\n")
    summary = combine_reports(project, registry, rejections, html, pdf, tests, regression)
    report_dir = project / "artifacts/extraction"
    for name, content in (("html", json_bytes(html)), ("pdf", pdf_bytes), ("document", json_bytes(summary))):
        atomic_write(report_dir / f"{name}_extraction_summary.json", content)
    print(f"Document Extraction: {summary['extractedSuccessfully']}/{summary['activeSources']} sources, "
          f"{summary['recordCount']} records")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
