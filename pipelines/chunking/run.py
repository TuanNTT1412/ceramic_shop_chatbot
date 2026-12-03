"""Build and publish the local, versioned text knowledge base."""

import argparse
from collections import Counter
import csv
from io import StringIO
from pathlib import Path
from shutil import copytree
from statistics import mean, median
import sys
import unittest
from uuid import uuid4

from pipelines.cleaning import common
from pipelines.cleaning.run import validate_cleaned
from pipelines.extraction.run import RESULT_FILES
from pipelines.filtering.run import STAGE_FILES, STATUSES, validate_decisions

from .corpus import build_corpus, counted_text, require


SCHEMA_VERSION = 1
PIPELINE_VERSION = "1.0.0"


def load_counter(config, path):
    from tokenizers import Tokenizer, __version__

    info = config["tokenizer"]
    require(info["method"] == "huggingface_tokenizers" and info["packageVersion"] == __version__,
            "Install the configured tokenizers package version")
    if path is None:
        cache = Path.home() / ".cache/huggingface/hub"
        path = cache / "models--BAAI--bge-m3/snapshots" / info["revision"] / "tokenizer.json"
    raw = path.read_bytes()
    require(common.digest(raw) == info["fileSha256"], f"Tokenizer SHA-256 mismatch: {path}")
    tokenizer = Tokenizer.from_str(raw.decode("utf-8"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    special = info["addSpecialTokens"]
    require(len(tokenizer.encode("pottery " * 2048, add_special_tokens=special).ids) >= 2048,
            "Tokenizer truncates long text")
    return lambda text: len(tokenizer.encode(text, add_special_tokens=special).ids)


def fingerprint(paths):
    return {name: common.file_hash(path) for name, path in sorted(paths.items())}


def read_input(project, source, report, cleaning_report):
    sid = source["sourceId"]
    extracted, hashes, raw = common.extraction_input(project, source)
    processed = project / "data/processed"
    cleaned_dir = processed / "cleaned" / sid
    filtered_dir = processed / "filtered" / sid
    for folder in (cleaned_dir, filtered_dir):
        require(folder.resolve().is_relative_to(processed.resolve()), f"Input outside processed data: {sid}")
    clean_paths = {name: cleaned_dir / name for name in ("cleaned.jsonl", "readable.md", "manifest.json")}
    filter_paths = {name: filtered_dir / name for name in STAGE_FILES}
    clean_hashes, filter_hashes = fingerprint(clean_paths), fingerprint(filter_paths)
    for manifest, expected, stage in ((clean_paths["manifest.json"], cleaning_report, "cleaning"),
                                      (filter_paths["manifest.json"], report, "filtering")):
        require(common.read_json(manifest) == {"stage": stage, **expected}
                and expected["status"] == "passed", f"{stage} manifest mismatch: {sid}")
    expected_inputs = {**hashes, "cleanedSha256": clean_hashes["cleaned.jsonl"]}
    require(report["inputs"] == expected_inputs and cleaning_report["inputs"] == hashes
            and {k: clean_hashes[k] for k in clean_hashes if k != "manifest.json"} == cleaning_report["outputSha256"]
            and {k: filter_hashes[k] for k in filter_hashes if k != "manifest.json"} == report["outputSha256"],
            f"Published input SHA-256 mismatch: {sid}")
    cleaned = common.read_rows(clean_paths["cleaned.jsonl"].read_bytes())
    validate_cleaned(extracted, cleaned)
    decisions = []
    for status in STATUSES:
        rows = common.read_rows(filter_paths[f"{status.lower()}.jsonl"].read_bytes())
        require(len(rows) == report["counts"][status] and all(
            r["selectionStatus"] == status and r["sourceId"] == sid and r["topics"] == source["topics"]
            for r in rows
        ), f"Filtering status or source mismatch: {sid} {status}")
        decisions.extend(rows)
    parents = {r["recordId"]: r for r in cleaned}
    for r in decisions:
        parent = parents[r["parentRecordIds"][0]]
        require(r["order"] == parent["order"] and r["headingPath"] == parent["headingPath"]
                and r["type"] == parent["type"] and r["occurrences"],
                f"Filtering provenance mismatch: {r['recordId']}")
    validate_decisions(cleaned, sorted(decisions, key=lambda r: (r["order"], r.get("textSpan", {}).get("start", 0))))
    upstream = {**{f"cleaned/{k}": v for k, v in clean_paths.items()},
                **{f"filtered/{k}": v for k, v in filter_paths.items()},
                **{f"extracted/{k}": processed / "extracted" / sid / k for k in RESULT_FILES},
                f"extracted/{sid}_quality_report.json": project / "artifacts/extraction" / f"{sid}_quality_report.json",
                "raw": raw}
    return decisions, upstream, {**expected_inputs, "cleanedFiles": clean_hashes, "filteringFiles": filter_hashes}


def token_stats(chunks, config):
    tokens = [c["tokenCount"] for c in chunks]
    low, high = config["minTargetTokens"], config["maxTargetTokens"]
    return {"min": min(tokens, default=0), "max": max(tokens, default=0),
            "mean": round(mean(tokens), 2) if tokens else 0, "median": median(tokens) if tokens else 0,
            "distribution": {"belowTarget": sum(n < low for n in tokens),
                             "withinTarget": sum(low <= n <= high for n in tokens),
                             "aboveTarget": sum(n > high for n in tokens)},
            "overLimit": sum(n > config["maxTokens"] for n in tokens)}


def chunk_counts(chunks, config):
    return {"chunks": len(chunks), "withContext": sum(bool(c["contextRecordIds"]) for c in chunks),
            "tableChunks": sum(c["contentType"] == "table" for c in chunks),
            "tokens": token_stats(chunks, config)}


def readable(chunks):
    return "\n\n".join(
        f"## {c['chunkId']}\n\n{counted_text(c['headingPath'], c['text'], '')}"
        + (f"\n\n### Ngữ cảnh đi kèm\n\n{c['contextText']}" if c["contextText"] else "")
        for c in chunks
    ).encode("utf-8") + b"\n"


def build(project, config, count):
    sources = common.active_sources(project)
    paths = {
        "registry": project / "data/sources.json",
        "extractionSummary": project / "artifacts/extraction/document_extraction_summary.json",
        "cleaningSummary": project / "artifacts/cleaning/cleaning_summary.json",
        "filteringSummary": project / "artifacts/filtering/filtering_summary.json",
    }
    baseline = fingerprint(paths)
    filtering = common.read_json(paths["filteringSummary"])
    cleaning = common.read_json(paths["cleaningSummary"])
    source_ids = {s["sourceId"] for s in sources}
    require(filtering["status"] == "passed" and filtering["policyVersion"] == config["filteringVersion"]
            and set(filtering["sources"]) == source_ids and set(config["contextBundles"]) <= source_ids,
            "Filtering summary or configured source list mismatch")
    chunks, tables, statistics, inputs, files, source_coverage = [], [], {}, {}, {}, {}
    upstream = {}
    context_only = 0
    for source in sources:
        sid = source["sourceId"]
        rows, source_paths, inputs[sid] = read_input(project, source, filtering["sources"][sid],
                                                      cleaning["sources"][sid])
        upstream.update({f"{sid}/{k}": v for k, v in source_paths.items()})
        context_only += sum(r["reasonCode"] == "context_only" for r in rows)
        source_chunks, source_tables, coverage = build_corpus(rows, config, count)
        chunks.extend(source_chunks)
        tables.extend(source_tables)
        source_coverage[sid] = coverage
        statistics[sid] = {**coverage, **chunk_counts(source_chunks, config)}
        payloads = {"chunks.jsonl": common.jsonl(source_chunks), "readable.md": readable(source_chunks)}
        local = {"schemaVersion": SCHEMA_VERSION, "pipelineVersion": PIPELINE_VERSION,
                 "sourceId": sid, "stats": statistics[sid], "inputs": inputs[sid],
                 "files": {key: common.digest(value) for key, value in payloads.items()}}
        files.update({f"{sid}/{name}": body for name, body in payloads.items()})
        files[f"{sid}/manifest.json"] = common.json_bytes(local)
    require(fingerprint(paths) == baseline, "Upstream summary or source registry changed")
    expected = {}
    for sid, hashes in inputs.items():
        expected[f"{sid}/raw"] = hashes["rawSha256"]
        for folder, key in (("extracted", "extractionOutputSha256"), ("cleaned", "cleanedFiles"),
                            ("filtered", "filteringFiles")):
            expected.update({f"{sid}/{folder}/{name}": sha for name, sha in hashes[key].items()})
    require(fingerprint(upstream) == expected, "RAW, extracted, cleaned or filtered data changed")
    coverage_totals = Counter()
    for coverage in source_coverage.values():
        coverage_totals.update(coverage)
    require(coverage_totals["selectedRecords"] == filtering["counts"]["SELECTED"]
            and coverage_totals["coveredRecords"] == coverage_totals["selectedRecords"]
            and len(tables) == filtering["tablesPreserved"]
            and len({c["chunkId"] for c in chunks}) == len(chunks), "Corpus coverage totals mismatch")
    files["chunks.jsonl"], files["tables.jsonl"] = common.jsonl(chunks), common.jsonl(tables)
    require(common.read_rows(files["chunks.jsonl"]) == chunks and common.read_rows(files["tables.jsonl"]) == tables,
            "Corpus or table JSONL round-trip failed")
    topics = {topic: {**chunk_counts([c for c in chunks if topic in c["topics"]], config),
                      "selectedRecords": sum(source_coverage[s["sourceId"]]["selectedRecords"]
                                             for s in sources if topic in s["topics"])}
              for topic in sorted({topic for s in sources for topic in s["topics"]})}
    manifest = {
        "schemaVersion": SCHEMA_VERSION, "pipelineVersion": PIPELINE_VERSION,
        "status": "passed", "config": config, "sourceCatalog": sources,
        "inputSummaries": baseline, "inputs": inputs,
        "chunkCatalog": [{"chunkId": c["chunkId"], "sourceId": c["sourceId"],
                          "contentSha256": c["contentSha256"]} for c in chunks],
        "tableCatalog": [{"tableId": t["tableId"], "sourceId": t["sourceId"],
                          "selectionStatus": t["selectionStatus"]} for t in tables],
        "files": {key: common.digest(value) for key, value in sorted(files.items())},
        "statistics": {**coverage_totals, **chunk_counts(chunks, config),
                       "sources": statistics, "topics": topics, "multiTopicCountsOverlap": True},
        "limitations": filtering["coverageLimitations"],
    }
    version = f"kb-v{SCHEMA_VERSION}-{common.digest(common.json_bytes(manifest))[:20]}"
    files["manifest.json"] = common.json_bytes({"kbVersion": version, **manifest})
    contextual = {rid for c in chunks for rid in c["contextRecordIds"]}
    context_only_used = {s["recordId"] for c in chunks for s in c["contextSegments"]
                         if s["reasonCode"] == "context_only"}
    above_target = manifest["statistics"]["tokens"]["distribution"]["aboveTarget"]
    quality = {
        "kbVersion": version, "status": "passed",
        "checks": {"provenance": True, "upstreamHashesUnchanged": True,
                   "completeProseCharacterCoverage": True, "completeScopedTableCellCoverage": True,
                   "acyclicContext": True, "uniqueChunkIds": True, "jsonlRoundTrip": True},
        "contextOnlyAvailable": context_only, "contextOnlyUsed": len(context_only_used),
        "distinctSupportingRecords": len(contextual), "validatedUpstreamFiles": len(upstream) + len(paths),
        "structuredTables": dict(Counter(t["selectionStatus"] for t in tables)),
        "fullTableCells": sum(len(row["cells"]) for t in tables for row in t["table"]["rows"]),
        "errors": 0, "warningCount": int(bool(above_target)),
        "warnings": [{"code": "above_target_within_limit", "chunks": above_target}] if above_target else [],
    }
    return version, files, manifest, quality


def statistics_csv(manifest):
    stats = manifest["statistics"]
    keys = ("selectedRecords", "chunks", "withContext", "tableChunks")
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("level", "id", *keys, "min", "max", "mean", "median",
                     "belowTarget", "withinTarget", "aboveTarget", "overLimit"))
    for level, groups in (("total", {"all": stats}), ("source", stats["sources"]), ("topic", stats["topics"])):
        for key, group in sorted(groups.items()):
            tokens = group["tokens"]
            writer.writerow([level, key, *(group[k] for k in keys), *(tokens[k] for k in ("min", "max", "mean", "median")),
                             *(tokens["distribution"][k] for k in ("belowTarget", "withinTarget", "aboveTarget")),
                             tokens["overLimit"]])
    return output.getvalue().encode("utf-8")


def write_files(folder, files):
    for name, contents in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    require({name: common.file_hash(folder / name) for name in files}
            == {name: common.digest(contents) for name, contents in files.items()},
            f"Staged files failed SHA-256 verification: {folder}")


def same_files(folder, files):
    return folder.is_dir() and {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} == set(files) and all(
        common.file_hash(folder / name) == common.digest(content) for name, content in files.items()
    )


def publish(project, run_dir, version, files, reports, *, stage="chunking", output="chunks", release_files=None):
    staged = run_dir / "candidate"
    write_files(staged / "chunks", files)
    write_files(staged / "reports", reports)
    release_files = files if release_files is None else release_files
    lock = run_dir.parent / ".publish-lock"
    lock.mkdir()
    changes = []
    try:
        release = project / "data/releases" / version
        require(not release.exists() or same_files(release, release_files), f"Immutable release differs: {version}")
        if not release.exists():
            if release_files is files:
                copytree(staged / "chunks", staged / "release")
            else:
                write_files(staged / "release", release_files)
            require(same_files(staged / "release", release_files), "Release copy failed SHA-256 verification")
        for name, dest, payloads in (
            ("chunks", project / "data/processed" / output, files),
            ("reports", project / "artifacts" / stage, reports),
            ("release", release, release_files),
        ):
            require(dest.resolve().is_relative_to(project), f"Publication outside project: {dest}")
            if same_files(dest, payloads):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            backup = run_dir / f"previous_{name}"
            if dest.exists():
                dest.rename(backup)
            changes.append((name, dest, backup))
            (staged / name).rename(dest)
    except Exception:
        for name, dest, backup in reversed(changes):
            if dest.exists():
                dest.rename(staged / name)
            if backup.exists():
                backup.rename(dest)
        raise
    finally:
        lock.rmdir()


def regression_tests(project):
    counts = {}
    for suite in ("extraction", "processing", "chunking"):
        tests = unittest.TestLoader().discover(str(project / "tests" / suite))
        result = unittest.TextTestRunner(stream=sys.stderr).run(tests)
        require(result.wasSuccessful() and result.testsRun, f"Failed regression suite: {suite}")
        counts[suite] = result.testsRun
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--tokenizer-file", type=Path)
    parser.add_argument("--verify-repeatability", action="store_true")
    parser.add_argument("--run-tests", action="store_true")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[2]
    config = common.read_json(args.config or Path(__file__).with_name("config.json"))
    run_dir = project / "archive/data/chunking" / uuid4().hex
    require(run_dir.resolve().is_relative_to(project), "Chunking archive outside project")
    run_dir.mkdir(parents=True)
    try:
        require(0 < config["minTargetTokens"] <= config["maxTargetTokens"] <= config["maxTokens"],
                "Invalid chunk token targets or hard limit")
        count = load_counter(config, args.tokenizer_file)
        result = build(project, config, count)
        version, files, manifest, quality = result
        if args.verify_repeatability:
            require(result == build(project, config, count), "Repeat build produced different output")
            quality["repeatability"] = {"status": "passed", "passes": 2, "filesCompared": len(files)}
        if args.run_tests:
            tests = regression_tests(project)
            quality["tests"] = {"status": "passed", "testsRun": sum(tests.values()), "suites": tests}
        reports = {
            "chunking_summary.json": common.json_bytes({
                "kbVersion": version, "status": "passed", "config": config,
                "statistics": manifest["statistics"], "limitations": manifest["limitations"],
            }),
            "chunking_quality_report.json": common.json_bytes(quality),
            "chunk_statistics.csv": statistics_csv(manifest),
        }
        common.atomic_write(run_dir / "run.json", common.json_bytes({
            "status": "staged", "kbVersion": version, "config": config, "quality": quality,
        }))
        publish(project, run_dir, version, files, reports)
        common.atomic_write(run_dir / "run.json", common.json_bytes({
            "status": "passed", "kbVersion": version, "config": config, "quality": quality,
        }))
        print(f"{version}: {manifest['statistics']['chunks']} chunks; {quality['errors']} validation errors")
    except Exception as exc:
        common.atomic_write(run_dir / "failure.json", common.json_bytes({
            "status": "failed", "reason": str(exc), "config": config,
        }))
        raise


if __name__ == "__main__":
    main()
