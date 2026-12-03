"""Apply reviewed source policies to cleaned records, preserving the audit trail."""

import argparse
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re

from pipelines.extraction.html_extractor import ExtractionError

from pipelines.cleaning import common
from pipelines.cleaning.run import VISIBLE_WRAP, normalize, render, run_cleaning


STATUSES = ("SELECTED", "HOLD", "EXCLUDED")
SHAPE_TYPES = {"heading", "caption"}
STAGE_FILES = ("selected.jsonl", "hold.jsonl", "excluded.jsonl", "selected-readable.md", "manifest.json")


def order_set(specification):
    orders = set()
    for chunk in specification.split(","):
        first, _, last = chunk.partition("-")
        start, end = int(first), int(last or first)
        if start > end or orders.intersection(range(start, end + 1)):
            raise ExtractionError(f"Invalid or repeated extraction order: {specification}")
        orders.update(range(start, end + 1))
    return orders


def indexed_rules(rows, policy, reasons):
    valid_orders = {row["order"] for row in rows}
    index = {}
    for rule in policy["groups"]:
        orders = order_set(rule["orders"])
        if not orders <= valid_orders or orders & index.keys():
            raise ExtractionError(f"Overlapping or unknown review orders: {rule['orders']}")
        index.update(dict.fromkeys(orders, rule))
    for text_order, rules in policy["splits"].items():
        order = int(text_order)
        if order not in valid_orders or order in index:
            raise ExtractionError(f"Overlapping or unknown split review order: {order}")
        index[order] = rules
    for value in index.values():
        for rule in value if isinstance(value, list) else [value]:
            if rule["status"] not in STATUSES or rule["reason"] not in reasons:
                raise ExtractionError("Invalid review status or reason code")
    return index


def find_anchor(text, anchor):
    pattern = r"\s+".join(re.escape(word) for word in anchor.split())
    matches = list(re.finditer(pattern, text))
    if len(matches) != 1:
        raise ExtractionError(f"Review boundary must match exactly once: {anchor}")
    return matches[0]


def split_paragraph(row, rules):
    if row["type"] != "paragraph" or rules[0]["before"] is not None:
        raise ExtractionError(f"Only reviewed paragraph boundaries may be split: {row['recordId']}")
    original = row["originalText"]
    offsets = [0]
    for rule in rules[1:]:
        start = find_anchor(original, rule["before"]).start()
        if not re.search(r"""[.!?…]["'”’)]*\s+$""", original[:start]):
            raise ExtractionError(f"Split is not at a sentence boundary: {row['recordId']}")
        offsets.append(start)
    offsets.append(len(original))
    if offsets != sorted(set(offsets)):
        raise ExtractionError(f"Split positions are not in document order: {row['recordId']}")

    link_positions = [(link, find_anchor(original, link["text"]).span()) for link in row.get("links", [])]
    parts = []
    for start, end in zip(offsets, offsets[1:]):
        part = deepcopy(row)
        part["recordId"] = f"{row['recordId']}-s{sha256(f'{start}:{end}'.encode()).hexdigest()[:10]}"
        part["originalText"] = original[start:end]
        part["cleanedText"], actions = normalize(part["originalText"])
        part["cleaningActions"] = [{"field": "cleanedText", "action": action} for action in actions]
        part["textSpan"] = {"start": start, "end": end, "unit": "python_character_offset_in_parent_originalText"}
        part["occurrences"][0]["textSpan"] = part["textSpan"]
        if "links" in part:
            part["links"] = [link for link, (left, right) in link_positions if start <= left and right <= end]
            if any(left < start < right or left < end < right for _, (left, right) in link_positions):
                raise ExtractionError(f"A split crosscuts a link: {row['recordId']}")
        if part["extractionFlagDispositions"].get("source_word_wrap") == "retained_visible_wrap":
            if not VISIBLE_WRAP.search(part["cleanedText"]):
                part["extractionFlagDispositions"]["source_word_wrap"] = "outside_fragment"
        parts.append(part)
    return parts


def choose(row, explicit, policy):
    def resolution(status, reason):
        return {"status": status, "reason": reason}

    if any(action["action"] == "suppress_document_furniture" for action in row["cleaningActions"]):
        return resolution("EXCLUDED", "document_furniture")
    dispositions = set(row["extractionFlagDispositions"].values())
    if explicit and explicit["status"] == "EXCLUDED":
        return explicit
    if "needs_visual_context" in dispositions:
        return resolution("HOLD", "visual_review")
    if row["type"] in SHAPE_TYPES or not row["cleanedText"]:
        return resolution("EXCLUDED", "context_only")
    if "needs_review" in dispositions:
        return resolution("HOLD", "unresolved_extraction")
    if "retained_visible_wrap" in dispositions and explicit and explicit["status"] == "SELECTED":
        if not explicit.get("verifiedWrap"):
            return resolution("HOLD", "unresolved_extraction")
    if explicit:
        return explicit
    if policy.get("fallback"):
        return resolution("EXCLUDED", policy["fallback"])
    return resolution("HOLD", "source_condition_unclear")


def filter_records(rows, policy, reasons):
    review = indexed_rules(rows, policy, reasons)
    by_order = {row["order"]: row for row in rows}
    decisions = []
    for row in rows:
        rule = review.get(row["order"])
        if isinstance(rule, list):
            segments = zip(split_paragraph(row, rule), rule, strict=True)
        else:
            segments = [(deepcopy(row), rule)]
        for part, explicit in segments:
            verdict = choose(part, explicit, policy)
            if note := verdict.get("verifiedWrap"):
                location = part["location"]
                if (verdict["status"] != "SELECTED" or not location.get("pdfPage")
                        or part["extractionFlagDispositions"].get("source_word_wrap") != "retained_visible_wrap"):
                    raise ExtractionError(f"Reviewed wrap does not match PDF fragment: {part['recordId']}")
                part["extractionFlagDispositions"]["source_word_wrap"] = "reviewed_legible_wrap"
                part["technicalReview"] = {"kind": "verified_line_wrap", "note": note, "location": location}
            constraints = list(dict.fromkeys([*policy["answerConstraints"], *verdict.get("constraints", []),
                                               "links_are_provenance_only"]))
            scope = {"code": verdict.get("scope", policy["scope"])}
            for field in ("tableRows", "tableColumns"):
                if field in verdict:
                    scope[field] = verdict[field]
            context = [by_order[order]["recordId"] for order in verdict.get("requiredContextOrders", [])
                       if order != row["order"]]
            part.update({
                "scope": scope, "answerConstraints": constraints, "requiredContextRecordIds": context,
                "selectionStatus": verdict["status"], "reasonCode": verdict["reason"],
                "reason": reasons[verdict["reason"]],
                "reviewStatus": "needs_source_review" if verdict["status"] == "HOLD" else "scope_reviewed",
                "knowledgeVerification": "not_expert_verified",
                "coverage": verdict.get("coverage", []),
            })
            if note := verdict.get("reviewNote"):
                part["decisionReviewNote"] = note
            decisions.append(part)
    return decisions


def validate_decisions(cleaned, decisions):
    by_parent = {row["recordId"]: [] for row in cleaned}
    by_id = {row["recordId"]: row for row in decisions}
    blocked = {"needs_review", "needs_visual_context", "retained_visible_wrap"}
    if len({row["recordId"] for row in decisions}) != len(decisions):
        raise ExtractionError("Duplicate filtered record ID")
    for row in decisions:
        if row["selectionStatus"] not in STATUSES or len(row["parentRecordIds"]) != 1:
            raise ExtractionError(f"Invalid decision: {row['recordId']}")
        by_parent[row["parentRecordIds"][0]].append(row)
        if row["selectionStatus"] == "SELECTED":
            for context_id in row["requiredContextRecordIds"]:
                context = by_id.get(context_id)
                if (not context or context["sourceId"] != row["sourceId"] or not context["cleanedText"]
                        or blocked.intersection(context["extractionFlagDispositions"].values())
                        or (context["selectionStatus"] != "SELECTED"
                            and (context["selectionStatus"], context["reasonCode"]) != ("EXCLUDED", "context_only"))):
                    raise ExtractionError(f"Selected record lacks usable context: {row['recordId']}")
            if (not row["cleanedText"] or not row["scope"]["code"] or not row["answerConstraints"]
                    or blocked.intersection(row["extractionFlagDispositions"].values())):
                raise ExtractionError(f"Selected record lacks text or usable extraction: {row['recordId']}")
        for key in ("tableRows", "tableColumns"):
            if key not in row["scope"]:
                continue
            table = row.get("table")
            positions = row["scope"][key]
            if not table or not positions:
                raise ExtractionError(f"Table scope has no source cells: {row['recordId']}")
            limit = len(table["rows"]) if key == "tableRows" else min(len(line["cells"]) for line in table["rows"])
            if positions != sorted(set(positions)) or any(type(index) is not int or not 1 <= index <= limit
                                                          for index in positions):
                raise ExtractionError(f"Invalid table scope: {row['recordId']}")
    for row in cleaned:
        parts = by_parent[row["recordId"]]
        if not parts or "".join(part["originalText"] for part in parts) != row["originalText"]:
            raise ExtractionError(f"Missing or overlapping source spans: {row['recordId']}")
        if any(part["location"] != row["location"] for part in parts):
            raise ExtractionError(f"Changed source locator: {row['recordId']}")
        if "table" in row and (len(parts) != 1 or row["table"] != parts[0].get("table")):
            raise ExtractionError(f"Filtered output lost table content or geometry: {row['recordId']}")
        if len(parts) > 1:
            expected = re.sub(r"\s+", "", row["cleanedText"])
            current = re.sub(r"\s+", "", "".join(part["cleanedText"] for part in parts))
            if expected != current:
                raise ExtractionError(f"Cleaning changed text while splitting: {row['recordId']}")


def filtering_input(project, source, policy):
    extraction, inputs, raw_path = common.extraction_input(project, source)
    if inputs["extractedSha256"] != policy["extractedSha256"]:
        raise ExtractionError("Review policy does not match the pinned extraction hash")
    folder = project / "data/processed/cleaned" / source["sourceId"]
    if not folder.resolve().is_relative_to(project / "data/processed/cleaned"):
        raise ExtractionError("Cleaned input is outside the published directory")
    manifest = common.read_json(folder / "manifest.json")
    data = (folder / "cleaned.jsonl").read_bytes()
    digest = common.digest(data)
    cleaned = common.read_rows(data)
    if (manifest["status"] != "passed" or manifest["inputs"] != inputs
            or manifest["outputSha256"]["cleaned.jsonl"] != digest
            or len(cleaned) != len(extraction)):
        raise ExtractionError("Cleaned input does not match its manifest and published extraction")
    for original, row in zip(extraction, cleaned, strict=True):
        if (row["parentRecordIds"] != [original["recordId"]] or row["recordId"] != original["recordId"]
                or row["location"] != original["location"] or row["originalText"] != original["text"]):
            raise ExtractionError("Cleaned input lost original record provenance")
    return cleaned, inputs, folder, digest, raw_path


def filter_source(project, source, policy, reasons, version):
    def build():
        rows, inputs, folder, digest, raw_path = filtering_input(project, source, policy)
        decisions = filter_records(rows, policy, reasons)
        validate_decisions(rows, decisions)
        groups = {state: [row for row in decisions if row["selectionStatus"] == state] for state in STATUSES}
        outputs = {f"{state.lower()}.jsonl": common.jsonl(group) for state, group in groups.items()}
        if any(common.read_rows(outputs[f"{state.lower()}.jsonl"]) != group for state, group in groups.items()):
            raise ExtractionError("Filtered JSONL failed round-trip verification")
        outputs["selected-readable.md"] = render(groups["SELECTED"], scoped_tables=True)
        common.check_unchanged(project, source["sourceId"], raw_path, inputs)
        if common.file_hash(folder / "cleaned.jsonl") != digest:
            raise ExtractionError("Cleaned input changed during filtering")
        table_details = [{
            "recordId": row["recordId"], "order": row["order"], "status": row["selectionStatus"],
            "rows": len(row["table"]["rows"]), "cells": sum(len(line["cells"]) for line in row["table"]["rows"]),
            "dataRows": sum(not line["isHeader"] for line in row["table"]["rows"]),
        } for row in decisions if "table" in row]
        return outputs, {
            "sourceId": source["sourceId"], "format": source["format"], "status": "passed", "topics": source["topics"],
            "inputRecords": len(rows), "outputDecisions": len(decisions),
            "splitParents": sum("textSpan" in row for row in decisions) - (len(decisions) - len(rows)),
            "counts": {key: len(value) for key, value in groups.items()},
            "reasonCounts": dict(sorted(Counter(row["reasonCode"] for row in decisions).items())),
            "selectedCoverage": dict(sorted(Counter(term for row in groups["SELECTED"] for term in row["coverage"]).items())),
            "tables": table_details, "policyVersion": version,
            "policySha256": common.digest(common.json_bytes({
                "policy": {key: value for key, value in policy.items() if key != "revision"}, "reasons": reasons,
            })),
            "inputs": {**inputs, "cleanedSha256": digest},
            "checks": {"allParentsAccountedFor": True, "unchangedRawAndExtraction": True, "provenance": True,
                       "selectedContextDependencies": True, "tablesPreserved": True, "jsonlRoundTrip": True},
        }
    return common.stage_source(project, source, "filtering", "filtered", build)


def run_filtering(project):
    document = common.read_json(project / "pipelines/filtering/review.json")
    sources = common.active_sources(project)
    if {source["sourceId"] for source in sources} != set(document["sources"]):
        raise ExtractionError("Filtering policy must cover exactly the active registry")
    reports = {source["sourceId"]: filter_source(project, source, document["sources"][source["sourceId"]],
                                                 document["reasons"],
                                                 document["sources"][source["sourceId"]].get("revision", document["version"]))
               for source in sources}
    counts, topics = Counter(), {}
    for report in reports.values():
        counts.update(report["counts"])
        for topic in report["topics"]:
            value = topics.setdefault(topic, {"sources": [], "counts": Counter(), "coverageTerms": set()})
            value["sources"].append(report["sourceId"])
            value["counts"].update(report["counts"])
            value["coverageTerms"].update(report["selectedCoverage"])
    for topic, value in topics.items():
        value["counts"] = dict(value["counts"])
        expected = set(document["coverageByTopic"][topic])
        value["uncoveredTerms"] = sorted(expected - value["coverageTerms"])
        value["coverageTerms"] = sorted(expected & value["coverageTerms"])
    summary = {
        "status": "passed", "sourceCount": len(reports), "policyVersion": document["version"],
        "inputRecords": sum(report["inputRecords"] for report in reports.values()),
        "outputDecisions": sum(counts.values()), "counts": dict(counts),
        "topicCountsIncludeMultiTopicSources": True, "topics": topics,
        "tablesPreserved": sum(len(report["tables"]) for report in reports.values()), "sources": reports,
        "coverageLimitations": document["coverageLimitations"],
    }
    common.write_summary(project, "filtering", summary)
    return summary


def output_hashes(project, include_cleaning):
    layouts = [("filtering", "filtered", STAGE_FILES)]
    if include_cleaning:
        layouts.append(("cleaning", "cleaned", ("cleaned.jsonl", "readable.md", "manifest.json")))
    result = {}
    for stage, folder, filenames in layouts:
        for row in common.active_sources(project):
            key = row["sourceId"]
            paths = [project / "data/processed" / folder / key / name for name in filenames]
            paths.append(project / "artifacts" / stage / f"{key}_quality_report.json")
            for path in paths:
                result[path.relative_to(project).as_posix()] = common.file_hash(path)
        summary = project / "artifacts" / stage / f"{stage}_summary.json"
        result[summary.relative_to(project).as_posix()] = common.file_hash(summary)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clean", action="store_true", help="Rebuild cleaning outputs before filtering.")
    parser.add_argument("--verify-repeatability", action="store_true", help="Hash and compare two complete runs.")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[2]
    if args.clean:
        run_cleaning(project)
    summary = run_filtering(project)
    if args.verify_repeatability:
        first = output_hashes(project, args.clean)
        if args.clean:
            run_cleaning(project)
        summary = run_filtering(project)
        if first != output_hashes(project, args.clean):
            raise ExtractionError("Cleaning or filtering outputs differ between runs")
        summary["repeatability"] = {"status": "passed", "filesCompared": len(first), "passes": 2,
                                    "includedCleaning": args.clean}
        common.write_summary(project, "filtering", summary)
    print(f"Filtering: {summary['sourceCount']} sources, {summary['outputDecisions']} decisions, {summary['counts']}")


if __name__ == "__main__":
    main()
