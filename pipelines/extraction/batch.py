"""Run the configured HTML sources twice and generate the extraction summary."""

from collections import Counter
from hashlib import file_digest
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .html_extractor import ExtractionError
from .run import RESULT_FILES, json_bytes, run_extraction


def result_hashes(project, source_id):
    directory = project / "data/processed/extracted" / source_id
    report = project / "artifacts/extraction" / f"{source_id}_quality_report.json"
    hashes = {}
    for path in [*(directory / name for name in RESULT_FILES), report]:
        with path.open("rb") as file:
            hashes[path.name] = file_digest(file, "sha256").hexdigest()
    return hashes


def run_batch(project):
    registry = json.loads((project / "data/sources.json").read_bytes())
    source_ids = [row["sourceId"] for row in registry if row["format"] == "html"]
    configs = json.loads((project / "pipelines/extraction/config.json").read_bytes())["sources"]
    if len(source_ids) != len(set(source_ids)) or set(source_ids) != set(configs):
        raise ExtractionError("HTML registry and extraction configurations must cover the same unique IDs")

    runs = {source_id: [] for source_id in source_ids}
    for _ in range(2):
        for source_id, results in runs.items():
            try:
                report = run_extraction(project, source_id)
                results.append({"report": report, "hashes": result_hashes(project, source_id)})
            except (ExtractionError, OSError) as exc:
                results.append({"error": str(exc)})

    sources, counts = {}, Counter()
    for source_id, results in runs.items():
        errors = [result["error"] for result in results if "error" in result]
        current = next((result for result in reversed(results) if "report" in result), None)
        reproduced = not errors and results[0]["hashes"] == results[1]["hashes"]
        if not errors and not reproduced:
            errors.append("Published files differ between runs")
        report = current["report"] if current else {}
        coverage = report.get("coverage", {})
        tables = coverage.get("tables", {}).get("details", [])
        entry = {
            "status": "passed" if not errors else "failed",
            "records": report.get("recordCount", 0),
            "counts": report.get("counts", {}),
            "rawSha256": report.get("rawSha256"),
            "tableCount": len(tables),
            "dataRows": sum(table["dataRows"] for table in tables),
            "coverage": {
                "status": coverage.get("status", "not_evaluated"),
                "rawTextNodes": coverage.get("rawTextNodes"),
                "coveredTextNodes": coverage.get("coveredTextNodes"),
                "uncoveredTextNodeCount": len(coverage.get("uncoveredTextNodes", [])),
                "excludedTextNodes": coverage.get("excludedInterface", {}).get("omittedTextNodesInArticleRegions"),
            },
            "traceability": "passed" if report.get("automaticChecks", {}).get("allRecordAndLinkSelectorsResolve")
            else "not_evaluated",
            "repeatability": {"status": "passed" if reproduced else "failed", "runs": len(results)},
            "articleTableChecks": report.get("articleTableChecks", {}),
            "warnings": report.get("warnings", []),
            "errors": errors,
            "outputSha256": current["hashes"] if current else {},
        }
        sources[source_id] = entry
        counts.update(entry["counts"])

    passed = sum(entry["status"] == "passed" for entry in sources.values())
    return {
        "status": "passed" if passed == len(sources) else "failed",
        "sourceCount": len(sources),
        "passedSources": passed,
        "failedSources": len(sources) - passed,
        "recordCount": sum(entry["records"] for entry in sources.values()),
        "counts": dict(counts),
        "tableCount": sum(entry["tableCount"] for entry in sources.values()),
        "dataRows": sum(entry["dataRows"] for entry in sources.values()),
        "errorCount": sum(len(entry["errors"]) for entry in sources.values()),
        "warningCount": sum(len(entry["warnings"]) for entry in sources.values()),
        "coveragePassedSources": sum(entry["coverage"]["status"] == "passed" for entry in sources.values()),
        "traceabilityPassedSources": sum(entry["traceability"] == "passed" for entry in sources.values()),
        "repeatabilityPassedSources": sum(entry["repeatability"]["status"] == "passed" for entry in sources.values()),
        "sources": sources,
    }


def main():
    project = Path(__file__).resolve().parents[2]
    report = run_batch(project)
    target = project / "artifacts/extraction/html_extraction_summary.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as file:
        temporary_path = Path(file.name)
        file.write(json_bytes(report))
    temporary_path.replace(target)
    print(f"HTML extraction: {report['passedSources']}/{report['sourceCount']} sources passed, "
          f"{report['recordCount']} records, {report['tableCount']} tables, {report['errorCount']} errors")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
