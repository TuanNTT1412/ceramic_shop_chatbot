"""Build and audit source-local knowledge chunks."""

from collections import Counter, defaultdict
from functools import lru_cache

from pipelines.cleaning.common import digest, json_bytes
from pipelines.extraction.html_extractor import ExtractionError


def require(condition, message):
    if not condition:
        raise ExtractionError(message)


class Context:
    """Resolve reviewed context as a DAG after collapsing explicit mutual groups."""

    def __init__(self, rows, groups):
        self.rows = {r["recordId"]: r for r in rows}
        require(len(self.rows) == len(rows), "Duplicate Filtering record ID")
        self.groups = {}
        for orders in groups:
            members = [r for r in rows if r["order"] in orders and r["selectionStatus"] == "SELECTED"]
            require(len(orders) == len(set(orders)) == len(members) > 1,
                    f"Invalid context bundle {orders}")
            ids = frozenset(r["recordId"] for r in members)
            require(not ids.intersection(self.groups), f"Overlapping context bundles {orders}")
            for r in members:
                rid = r["recordId"]
                require(ids - {rid} <= set(r["requiredContextRecordIds"]),
                        f"Context bundle is not fully mutual: {orders}")
                self.groups[rid] = ids

        self.edges = defaultdict(set)
        for rid, row in self.rows.items():
            refs = row["requiredContextRecordIds"]
            require(len(refs) == len(set(refs)) and rid not in refs, f"Invalid context list: {rid}")
            for ref in refs:
                target = self.rows.get(ref)
                require(target and self.compatible(row, target), f"Invalid context {rid} -> {ref}")
                node, dependency = self.node(rid), self.node(ref)
                if node != dependency:
                    self.edges[node].add(dependency)
        self.closures = {}
        for rid in self.rows:
            self.visit(self.node(rid), set())

    def node(self, rid):
        return self.groups.get(rid, frozenset([rid]))

    @staticmethod
    def compatible(row, target):
        if (row["selectionStatus"] != "SELECTED" or row["sourceId"] != target["sourceId"]
                or not target["cleanedText"] or not target["location"]
                or row["scope"]["code"] != target["scope"]["code"]):
            return False
        heading = row["headingPath"]
        anchor = target["headingPath"]
        if not heading or not anchor or heading[0] != anchor[0]:
            return False
        if target["selectionStatus"] == "SELECTED":
            return target["type"] != "table"
        if target["reasonCode"] != "context_only" or target["selectionStatus"] != "EXCLUDED":
            return False
        if target["order"] >= row["order"] or heading[:len(anchor)] != anchor:
            return False
        if target["type"] == "heading":
            return target["cleanedText"] == anchor[-1]
        return row["order"] - target["order"] == 1

    def visit(self, node, visiting):
        require(node not in visiting, f"Cyclic context references: {sorted(node)}")
        if node not in self.closures:
            visiting.add(node)
            closure = set(node)
            for dependency in self.edges[node]:
                closure.update(self.visit(dependency, visiting))
            visiting.remove(node)
            self.closures[node] = closure
        return self.closures[node]

    def for_records(self, ids):
        additional = set().union(*(self.closures[self.node(rid)] for rid in ids)) - set(ids)
        return sorted(additional, key=lambda rid: (self.rows[rid]["order"], rid))


def table_entry(row):
    return {
        "tableId": f"{row['recordId']}-table", "recordId": row["recordId"],
        "sourceId": row["sourceId"], "topics": row["topics"], "headingPath": row["headingPath"],
        "location": row["location"], "occurrences": row["occurrences"],
        "selectionStatus": row["selectionStatus"], "reasonCode": row["reasonCode"],
        "scope": row["scope"], "answerConstraints": row["answerConstraints"], "table": row["table"],
    }


def coordinates(row):
    table = row["table"]
    return {
        i: row["scope"].get("tableColumns", list(range(1, len(line["cells"]) + 1)))
        for i, line in enumerate(table["rows"], 1)
        if i in row["scope"].get("tableRows", range(1, len(table["rows"]) + 1))
    }


def segment(row, *, table_rows=None):
    result = {
        "recordId": row["recordId"], "parentRecordIds": row["parentRecordIds"],
        "sourceOrder": row["order"], "headingPath": row["headingPath"],
        "location": row["location"], "occurrences": row["occurrences"],
        "selectionStatus": row["selectionStatus"], "reasonCode": row["reasonCode"],
        "scope": row["scope"], "answerConstraints": row["answerConstraints"],
        "knowledgeVerification": row["knowledgeVerification"],
        "originalTextSpan": row.get("textSpan", {
            "start": 0, "end": len(row["originalText"]),
            "unit": "python_character_offset_in_parent_originalText",
        }),
    }
    if table_rows is None:
        result["cleanedTextSpan"] = {"start": 0, "end": len(row["cleanedText"])}
        result["text"] = row["cleanedText"]
        if "list" in row:
            result["list"] = row["list"]
        return result

    table = row["table"]
    cols = coordinates(row)
    result["tableId"] = f"{row['recordId']}-table"
    result["tableRows"] = []
    for idx in table_rows:
        cells = [
            {**table["rows"][idx - 1]["cells"][col - 1], "columnIndex": col}
            for col in cols[idx]
        ]
        result["tableRows"].append({"rowIndex": idx, "cells": cells})
    result["tableCaption"] = table.get("caption")
    # Keep each table row on one rendered line, including HTML cells with list-like contents.
    lines = [
        " | ".join(cell["text"].replace("|", r"\|").replace("\n", "<br>") for cell in line["cells"])
        for line in result["tableRows"]
    ]
    result["text"] = "\n".join(([result["tableCaption"]] if result["tableCaption"] else []) + lines)
    return result


def counted_text(heading, text, supplemental):
    return "\n\n".join(part for part in (" › ".join(heading), text, supplemental) if part)


def build_corpus(rows, config, count):
    sid = rows[0]["sourceId"]
    ordered = sorted(rows, key=lambda r: (r["order"], r.get("textSpan", {}).get("start", 0)))
    context = Context(ordered, config["contextBundles"].get(sid, []))
    tables = [table_entry(row) for row in ordered if row["type"] == "table"]
    chunks = []
    target, limit = config["maxTargetTokens"], config["maxTokens"]

    @lru_cache(maxsize=None)
    def context_segment(rid):
        return segment(context.rows[rid])

    def candidate(parts, content_type):
        ids = list(dict.fromkeys(p["recordId"] for p in parts))
        base = context.rows[ids[0]]
        context_ids = context.for_records(ids)
        supporting = [context_segment(rid) for rid in context_ids]
        text = "\n\n".join(p["text"] for p in parts)
        supplemental = "\n\n".join(p["text"] for p in supporting)
        return {
            "sourceId": sid, "topics": base["topics"], "headingPath": base["headingPath"],
            "contentType": content_type, "text": text, "contextText": supplemental,
            "tokenCount": count(counted_text(base["headingPath"], text, supplemental)),
            "tokenizer": config["tokenizer"], "recordIds": ids, "contextRecordIds": context_ids,
            "segments": parts, "contextSegments": supporting,
            "scope": base["scope"], "answerConstraints": base["answerConstraints"],
            "evidenceStatus": {"technical": "passed", "selection": "SELECTED",
                               "expertVerification": base["knowledgeVerification"]},
            "contentSha256": digest(text.encode("utf-8")),
        }

    def append(item):
        require(item["tokenCount"] <= limit, f"Atomic unit exceeds {limit} tokens: {item['recordIds']}")
        identity = {"chunk": item, "config": config}
        chunks.append({"chunkId": f"{sid}-chunk-{digest(json_bytes(identity))[:24]}", **item})

    def add_table(row):
        indexes = list(coordinates(row))
        header = [i for i in indexes if row["table"]["rows"][i - 1]["isHeader"]]
        data = [i for i in indexes if i not in header]
        require(data and indexes[:len(header)] == header, f"Invalid table header layout: {row['recordId']}")
        for i in indexes:
            require(all(c["rowSpan"] == c["colSpan"] == "1" for c in row["table"]["rows"][i - 1]["cells"]),
                    f"Table requires merged-cell handling: {row['recordId']}")
        pending = []
        for i in data:
            item = candidate([segment(row, table_rows=header + pending + [i])], "table")
            if pending and item["tokenCount"] > target:
                append(candidate([segment(row, table_rows=header + pending)], "table"))
                pending = []
            pending.append(i)
        append(candidate([segment(row, table_rows=header + pending)], "table"))

    pending = []
    key = None
    for row in ordered:
        next_key = (row["headingPath"], row["topics"], row["scope"], row["answerConstraints"],
                    row["type"], row["knowledgeVerification"])
        if row["selectionStatus"] != "SELECTED" or row["type"] == "table" or next_key != key:
            if pending:
                append(candidate(pending, key[4]))
                pending = []
        if row["selectionStatus"] != "SELECTED":
            continue
        if row["type"] == "table":
            add_table(row)
            continue
        part = segment(row)
        if pending and candidate(pending + [part], row["type"])["tokenCount"] > target:
            append(candidate(pending, key[4]))
            pending = []
        pending.append(part)
        key = next_key
    if pending:
        append(candidate(pending, key[4]))
    return chunks, tables, audit(chunks, context, config, count)


def audit(chunks, context, config, count):
    text_coverage, table_coverage = Counter(), defaultdict(Counter)
    require(len({c["chunkId"] for c in chunks}) == len(chunks), "Duplicate chunk ID")
    for chunk in chunks:
        cid = chunk["chunkId"]
        text = "\n\n".join(p["text"] for p in chunk["segments"])
        supplemental = "\n\n".join(p["text"] for p in chunk["contextSegments"])
        require(text.strip() and text == chunk["text"] and supplemental == chunk["contextText"]
                and digest(text.encode("utf-8")) == chunk["contentSha256"]
                and count(counted_text(chunk["headingPath"], text, supplemental)) == chunk["tokenCount"]
                <= config["maxTokens"], f"Invalid content or token count: {cid}")
        require(chunk["recordIds"] == list(dict.fromkeys(p["recordId"] for p in chunk["segments"]))
                and chunk["contextRecordIds"] == context.for_records(chunk["recordIds"])
                == [p["recordId"] for p in chunk["contextSegments"]], f"Invalid context: {cid}")
        for part in chunk["contextSegments"]:
            require(part == segment(context.rows[part["recordId"]]), f"Context provenance changed: {cid}")
        for part in chunk["segments"]:
            rid = part["recordId"]
            row = context.rows[rid]
            require(row["selectionStatus"] == "SELECTED" and row["sourceId"] == chunk["sourceId"]
                    and row["headingPath"] == chunk["headingPath"] and row["location"] and row["occurrences"]
                    and row["scope"] == chunk["scope"] and row["answerConstraints"] == chunk["answerConstraints"],
                    f"Invalid source or scope: {cid}")
            indices = [line["rowIndex"] for line in part["tableRows"]] if "tableRows" in part else None
            require(part == segment(row, table_rows=indices), f"Source segment changed: {cid}")
            if indices is None:
                text_coverage[rid] += 1
            else:
                require(indices == sorted(set(indices)), f"Repeated or unordered table row: {cid}")
                for line in part["tableRows"]:
                    table_coverage[rid].update((line["rowIndex"], c["columnIndex"]) for c in line["cells"])
    characters = cells = table_rows = 0
    selected = [r for r in context.rows.values() if r["selectionStatus"] == "SELECTED"]
    for row in selected:
        rid = row["recordId"]
        if row["type"] != "table":
            require(text_coverage[rid] == 1, f"Incomplete text coverage: {rid}")
            characters += len(row["cleanedText"])
            continue
        expected = {(idx, col) for idx, columns in coordinates(row).items() for col in columns}
        actual = table_coverage[rid]
        require(set(actual) == expected and all(uses == 1 or row["table"]["rows"][idx - 1]["isHeader"]
                                                for (idx, _), uses in actual.items()),
                f"Incomplete or repeated table cell: {rid}")
        cells += len(expected)
        table_rows += len({idx for idx, _ in expected})
    return {"selectedRecords": len(selected), "coveredRecords": len(selected),
            "eligibleProseCharacters": sum(len(r["cleanedText"]) for r in selected if r["type"] != "table"),
            "coveredProseCharacters": characters, "coveredTableCells": cells, "coveredTableRows": table_rows}
