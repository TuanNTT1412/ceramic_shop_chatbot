"""Verify repeatability and render review evidence for the configured PDFs."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import pymupdf

from .batch import result_hashes
from .html_extractor import ExtractionError
from .run import checked_source, json_bytes, run_extraction


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        staged = Path(file.name)
        file.write(content)
    staged.replace(path)


def evidence(project, source_id, config):
    specs = [config[key] for key in ("table", "chart") if key in config]
    if not specs:
        return []
    _, raw_path, raw, digest = checked_source(project, source_id, "pdf")
    assets = []
    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        for spec in specs:
            number = spec["page"]
            filename = spec["evidence"]
            if Path(filename).name != filename or not filename.endswith(".png"):
                raise ExtractionError(f"Invalid PDF evidence filename: {filename}")
            page = doc[number - 1]
            png = page.get_pixmap(matrix=pymupdf.Matrix(1.7, 1.7), alpha=False).tobytes("png")
            relative = Path("artifacts/extraction/pdf_evidence") / filename
            if sha256(raw_path.read_bytes()).hexdigest() != digest:
                raise ExtractionError("RAW changed while rendering PDF evidence")
            atomic_write(project / relative, png)
            assets.append({"file": relative.as_posix(), "pdfPage": number, "sha256": sha256(png).hexdigest()})
    return assets


def run_pdf_batch(project):
    configs = json.loads((project / "pipelines/extraction/pdf_config.json").read_bytes())["pdfSources"]
    results, counts = {}, Counter()
    for source_id, config in configs.items():
        entry = {"status": "failed", "errors": []}
        try:
            first = run_extraction(project, source_id)
            first_hashes = result_hashes(project, source_id)
            first_assets = evidence(project, source_id, config)
            report = run_extraction(project, source_id)
            hashes = result_hashes(project, source_id)
            assets = evidence(project, source_id, config)
            if first != report or first_hashes != hashes or first_assets != assets:
                raise ExtractionError("PDF outputs or evidence differ between two runs")
            entry.update({
                "status": "passed",
                "recordCount": report["recordCount"], "counts": report["counts"],
                "tableCount": report["tableCount"], "chartCount": report["chartCount"],
                "selectedPages": report["selectedPages"], "processedPages": report["processedPages"],
                "pagesWithErrors": report["pagesWithErrors"], "pagesWithWarnings": report["pagesWithWarnings"],
                "selectedTextLines": sum(page["selectedTextLines"] for page in report["pageDiagnostics"]),
                "coveredTextLines": sum(page["coveredTextLines"] for page in report["pageDiagnostics"]),
                "warnings": report["warnings"], "rawSha256": report["rawSha256"],
                "tableChecks": report["tables"], "repeatability": "passed", "outputSha256": hashes, "evidence": assets,
            })
            counts.update(report["counts"])
        except (ExtractionError, OSError) as exc:
            entry["errors"].append(str(exc))
        results[source_id] = entry
    passed = sum(entry["status"] == "passed" for entry in results.values())
    return {
        "status": "passed" if passed == len(results) else "failed",
        "sourceCount": len(results), "passedSources": passed, "failedSources": len(results) - passed,
        "recordCount": sum(counts.values()), "counts": dict(counts),
        "tableCount": counts["table"], "chartCount": counts["chart"],
        "selectedPageCount": sum(len(entry.get("selectedPages", [])) for entry in results.values()),
        "errorCount": sum(len(entry["errors"]) for entry in results.values()),
        "sources": results,
    }


def main():
    project = Path(__file__).resolve().parents[2]
    report = run_pdf_batch(project)
    atomic_write(project / "artifacts/extraction/pdf_extraction_summary.json", json_bytes(report))
    print(f"PDF extraction: {report['passedSources']}/{report['sourceCount']} sources passed, "
          f"{report['recordCount']} records, {report['errorCount']} errors")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
