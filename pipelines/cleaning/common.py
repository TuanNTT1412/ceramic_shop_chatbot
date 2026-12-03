"""Integrity checks and staged publication shared by cleaning and filtering."""

from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from pipelines.extraction.batch import result_hashes
from pipelines.extraction.html_extractor import ExtractionError
from pipelines.extraction.run import checked_source, json_bytes, publish
from pipelines.extraction.pdf_batch import atomic_write


def read_json(path):
    return json.loads(path.read_bytes())


def digest(data):
    return sha256(data).hexdigest()


def file_hash(path):
    return digest(path.read_bytes())


def jsonl(rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")


def read_rows(data):
    return [json.loads(line) for line in data.decode("utf-8").split("\n") if line]


def active_sources(project):
    registry = read_json(project / "data/sources.json")
    ids = [row["sourceId"] for row in registry]
    rejections = read_json(project / "data/source_selection.json")["rejections"]
    if (len(set(ids)) != len(ids) or any(not re.fullmatch(r"[A-Z][A-Z0-9_-]*", key) for key in ids)
            or set(ids) & {row["sourceId"] for row in rejections}):
        raise ExtractionError("Invalid active source registry or rejected source in active registry")
    return registry


def extraction_input(project, source):
    """Use the verified extraction summary and RAW registry as the input contract."""
    source_id = source["sourceId"]
    _, raw_path, _, raw_hash = checked_source(project, source_id, source["format"])
    path = project / "data/processed/extracted" / source_id
    if not path.resolve().is_relative_to(project / "data/processed/extracted"):
        raise ExtractionError("Extraction input is outside the published directory")
    baseline = read_json(project / "artifacts/extraction/document_extraction_summary.json")["sources"][source_id]
    hashes = result_hashes(project, source_id)
    if baseline["status"] != "passed" or baseline["rawSha256"] != raw_hash or hashes != baseline["outputSha256"]:
        raise ExtractionError(f"Published extraction or RAW does not match the verified summary: {source_id}")
    manifest = read_json(path / "manifest.json")
    data = (path / "extracted.jsonl").read_bytes()
    data_hash = digest(data)
    rows = read_rows(data)
    ids = {row["recordId"] for row in rows}
    if (data_hash != manifest["outputs"]["extracted.jsonl"]["sha256"] or manifest["rawSha256"] != raw_hash
            or len(rows) != len(ids) or len(rows) != manifest["recordCount"]
            or any(row["sourceId"] != source_id or row["order"] != index or not row["location"]
                   for index, row in enumerate(rows, 1))):
        raise ExtractionError(f"Invalid extraction records or manifest: {source_id}")
    return rows, {
        "rawSha256": raw_hash,
        "extractedSha256": data_hash,
        "extractionOutputSha256": hashes,
    }, raw_path


def check_unchanged(project, source_id, raw_path, inputs):
    if (file_hash(raw_path) != inputs["rawSha256"]
            or result_hashes(project, source_id) != inputs["extractionOutputSha256"]):
        raise ExtractionError(f"RAW or extraction changed during processing: {source_id}")


def stage_source(project, source, stage, folder, build):
    source_id = source["sourceId"]
    run_dir = project / "archive/data" / stage / source_id / uuid4().hex
    if not run_dir.resolve().is_relative_to(project):
        raise ExtractionError("Archive directory is outside project")
    run_dir.mkdir(parents=True)
    candidate = run_dir / "candidate"
    candidate.mkdir()
    try:
        outputs, report = build()
        hashes = {}
        for name, content in outputs.items():
            file = candidate / name
            file.write_bytes(content)
            if file.read_bytes() != content:
                raise ExtractionError(f"Staged file changed on write: {file.name}")
            hashes[name] = digest(content)
        report["outputSha256"] = hashes
        (candidate / "manifest.json").write_bytes(json_bytes({
            "stage": stage, "sourceId": source_id, **report,
        }))
        staged_report = run_dir / "quality_report.json"
        staged_report.write_bytes(json_bytes(report))
        publish(project, source_id, run_dir, candidate, staged_report, stage=stage, output_folder=folder,
                filenames=(*outputs, "manifest.json"))
        return report
    except Exception as exc:
        failure = {"stage": stage, "sourceId": source_id, "runId": run_dir.name, "status": "failed",
                   "reason": str(exc)}
        (run_dir / "failure.json").write_bytes(json_bytes(failure))
        raise ExtractionError(f"{source_id}: {exc} (archive: {run_dir})") from exc


def write_summary(project, stage, summary):
    path = project / "artifacts" / stage / f"{stage}_summary.json"
    atomic_write(path, json_bytes(summary))
