"""Extract reviewed prose and structured table claims from a pinned KB."""

from collections import Counter, defaultdict
from pathlib import Path
import re
import unicodedata

from pipelines.cleaning import common
from pipelines.chunking.corpus import require
from pipelines.chunking.run import fingerprint, read_input


ELEMENTS = {
    "Kim": ("metal", "Metal"), "Mộc": ("wood", "Wood"), "Thủy": ("water", "Water"),
    "Hỏa": ("fire", "Fire"), "Thổ": ("earth", "Earth"),
}
COLOURS = {"Blue-green": "Lam lục", "Red": "Đỏ", "Yellow": "Vàng", "White": "Trắng", "Black": "Đen"}
METHOD = "kb_table_rule"
LUNAR = ["theo phương pháp truyền thống của PT03", "mốc mùng 1 Tết", "không áp dụng cho cung mệnh"]


def slug(text):
    folded = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    ascii_text = folded.encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")


class KnowledgeBase:
    def __init__(self, project, version):
        require(bool(re.fullmatch(r"kb-v\d+-[0-9a-f]{20}", version)), "Invalid KB version")
        directory = project / "data/releases" / version
        require(directory.resolve().is_relative_to((project / "data/releases").resolve()), "KB path escapes releases")
        self.manifest = common.read_json(directory / "manifest.json")
        manifest = self.manifest
        payload = {k: v for k, v in manifest.items() if k != "kbVersion"}
        expected = f"kb-v{manifest['schemaVersion']}-{common.digest(common.json_bytes(payload))[:20]}"
        require(expected == version == manifest["kbVersion"] and manifest["status"] == "passed", "Invalid KB manifest")
        self.paths = {f"kb/{name}": directory / name for name in (*manifest["files"], "manifest.json")}
        for name, sha in manifest["files"].items():
            path = self.paths[f"kb/{name}"]
            require(path.resolve().is_relative_to(directory.resolve()) and common.file_hash(path) == sha,
                    f"KB hash mismatch: {name}")
        rows = common.read_rows((directory / "chunks.jsonl").read_bytes())
        self.chunks = {r["chunkId"]: r for r in rows}
        self.table_segments = {}
        self.prose = defaultdict(list)
        require(len(self.chunks) == len(rows) == manifest["statistics"]["chunks"], "KB chunk count mismatch")
        require(manifest["chunkCatalog"] == [
            {k: r[k] for k in ("chunkId", "sourceId", "contentSha256")} for r in rows
        ], "KB chunk catalog mismatch")
        for row in rows:
            require(common.digest(row["text"].encode()) == row["contentSha256"], f"Chunk text hash: {row['chunkId']}")
            require(row["evidenceStatus"]["selection"] == "SELECTED", "Non-selected KB chunk")
            for seg in row["segments"]:
                require(seg["selectionStatus"] == "SELECTED" and seg["location"], "Invalid KB evidence segment")
                if "tableId" not in seg:
                    self.prose[row["sourceId"], seg["sourceOrder"]].append((row, seg))
                    continue
                for line in seg["tableRows"]:
                    index = (seg["tableId"], line["rowIndex"])
                    if index in self.table_segments:
                        require(self.table_segments[index][2] == line, f"Inconsistent table row {index}")
                    else:
                        self.table_segments[index] = (row, seg, line)
        table_rows = common.read_rows((directory / "tables.jsonl").read_bytes())
        self.tables = {r["tableId"]: r for r in table_rows}
        require(manifest["tableCatalog"] == [
            {k: r[k] for k in ("tableId", "sourceId", "selectionStatus")} for r in table_rows
        ] and len(self.tables) == len(table_rows), "KB table catalog mismatch")
        self.sources = {s["sourceId"]: s for s in manifest["sourceCatalog"]}

        # Revalidate published upstream against both its own reports and the KB pin.
        reports = {
            "registry": project / "data/sources.json",
            "extractionSummary": project / "artifacts/extraction/document_extraction_summary.json",
            "cleaningSummary": project / "artifacts/cleaning/cleaning_summary.json",
            "filteringSummary": project / "artifacts/filtering/filtering_summary.json",
        }
        require(fingerprint(reports) == manifest["inputSummaries"], "Upstream summaries changed since KB release")
        cleaning = common.read_json(reports["cleaningSummary"])["sources"]
        filtering = common.read_json(reports["filteringSummary"])["sources"]
        self.paths.update(reports)
        for sid, source in self.sources.items():
            _, paths, observed = read_input(project, source, filtering[sid], cleaning[sid])
            require(observed == manifest["inputs"][sid], f"RAW/Extraction/Cleaning/Filtering hash mismatch: {sid}")
            self.paths.update({f"{sid}/{k}": v for k, v in paths.items()})
        self.baseline = fingerprint(self.paths)

    def verify_unchanged(self):
        require(fingerprint(self.paths) == self.baseline, "Upstream inputs changed while building KG")

    def evidence(self, chunk, seg):
        return {
            "chunkId": chunk["chunkId"], "sourceId": chunk["sourceId"], "recordId": seg["recordId"],
            "sourceOrder": seg["sourceOrder"], "parentRecordIds": seg["parentRecordIds"],
            "location": seg["location"], "originalTextSpan": seg["originalTextSpan"],
            "sourceScope": seg["scope"], "answerConstraints": seg["answerConstraints"],
            "contextRecordIds": chunk["contextRecordIds"], "sourceSha256": self.sources[chunk["sourceId"]]["sha256"],
        }

    def prose_evidence(self, sid, order, anchor=None):
        matches = [(c, s) for c, s in self.prose[sid, order] if anchor is None or anchor in s["text"]]
        require(len(matches) == 1, f"Review anchor must match one selected segment: {sid} #{order}")
        chunk, seg = matches[0]
        require(anchor is None or seg["text"].count(anchor) == 1, f"Ambiguous prose anchor: {sid} #{order}")
        # Preserve the full reviewed segment so limiting clauses remain in evidence.
        return {**self.evidence(chunk, seg), "textSpan": {"start": 0, "end": len(seg["text"])}, "quote": seg["text"]}

    def cell_evidence(self, table, idx, columns):
        tid = table["tableId"]
        require(table["selectionStatus"] == "SELECTED" and (tid, idx) in self.table_segments,
                f"Unselected table row: {tid}#{idx}")
        chunk, seg, line = self.table_segments[tid, idx]
        allowed = {c["columnIndex"]: c for c in line["cells"]}
        require(len(set(columns)) == len(columns) and set(columns) <= allowed.keys(),
                f"Column outside selected table scope: {tid}#{idx}")
        cells = []
        for col in columns:
            cell = table["table"]["rows"][idx - 1]["cells"][col - 1]
            require({**cell, "columnIndex": col} == allowed[col], f"Cell differs from full KB table: {tid}#{idx}/{col}")
            e = {"columnIndex": col, "text": cell["text"]}
            if "boundingBox" in cell:
                e["boundingBox"] = cell["boundingBox"]
            cells.append(e)
        return {**self.evidence(chunk, seg), "tableId": tid, "rowIndex": idx, "cells": cells}

    def verify_evidence(self, evidence):
        if "tableId" in evidence:
            table = self.tables[evidence["tableId"]]
            expected = self.cell_evidence(table, evidence["rowIndex"], [c["columnIndex"] for c in evidence["cells"]])
        else:
            chunk = self.chunks[evidence["chunkId"]]
            matching = [s for s in chunk["segments"] if s["recordId"] == evidence["recordId"] and "tableId" not in s]
            require(len(matching) == 1, "No matched SELECTED prose evidence")
            seg = matching[0]
            span = evidence["textSpan"]
            require(0 <= span["start"] < span["end"] <= len(seg["text"]), "Invalid claim text offsets")
            expected = {**self.evidence(chunk, seg), "textSpan": span,
                        "quote": seg["text"][span["start"]:span["end"]]}
        require(evidence == expected, f"Invalid evidence provenance: {evidence['chunkId']}")


class Extraction:
    def __init__(self, kb, review):
        self.kb = kb
        self.review = review
        self.entities = {}
        self.candidates = []
        self.terms = set()
        self.elements = {label: self.entity("Element", key, label, [english])
                         for label, (key, english) in ELEMENTS.items()}

    def entity(self, kind, key, name, aliases=()):
        eid = f"{kind}:{key}"
        record = {"entityId": eid, "domainType": kind, "name": name, "aliases": sorted(set(aliases))}
        require(eid not in self.entities or self.entities[eid] == record, f"Canonical entity collision: {eid}")
        self.entities[eid] = record
        self.terms.update((kind, form.casefold()) for form in [name, *record["aliases"]])
        return eid

    def curated_entity(self, eid):
        kind, key = eid.split(":", 1)
        metadata = self.review["entities"][eid]
        return self.entity(kind, key, metadata["name"], metadata["aliases"])

    def add(self, *, subject, predicate, statement, scope, evidence, conditions=(), kind="traditional",
            polarity="positive", method=METHOD, hold=None, **target):
        require(set(target) in ({"object"}, {"value"}), "Claim must have exactly one object or value")
        semantics = {"subject": subject, "predicate": predicate, **target, "scope": scope,
                     "conditions": sorted(set(conditions)), "claimType": kind, "polarity": polarity}
        cid = "claim-" + common.digest(common.json_bytes(semantics))[:24]
        for item in evidence:
            self.kb.verify_evidence(item)
        eid = "candidate-" + common.digest(common.json_bytes([cid, evidence, method]))[:24]
        self.candidates.append({
            "candidateId": eid, "claimId": cid, **semantics, "statement": statement, "evidence": evidence,
            "answerConstraints": sorted({x for item in evidence for x in item["answerConstraints"]}),
            "evidenceChunkIds": sorted({item["chunkId"] for item in evidence}),
            "extractionMethod": method, "reviewStatus": "hold" if hold else "development_reviewed",
            "knowledgeVerification": "not_expert_verified", **({"holdReason": hold} if hold else {}),
        })

    def prose_claims(self):
        for p in self.review["prose"]:
            target = {"object": self.curated_entity(p["object"])} if "object" in p else {"value": p["value"]}
            self.add(subject=self.curated_entity(p["subject"]), predicate=p["predicate"],
                     statement=p["statement"], conditions=p["conditions"], scope=p["scope"], polarity=p["polarity"],
                     kind=p["claimType"], method="reviewed_prose",
                     evidence=[self.kb.prose_evidence(p["sourceId"], p["order"], p.get("anchor"))],
                     hold=p.get("holdReason"), **target)
        relations = Counter()
        for order in range(7, 17):
            e = self.kb.prose_evidence("PT02", order)
            match = re.search(r"- (\w+) (sinh|khắc) (\w+),", e["quote"])
            require(match and match[1] in self.elements and match[3] in self.elements, "Unexpected PT02 relation")
            left, verb, right = match.groups()
            predicate = {"sinh": "GENERATES", "khắc": "CONTROLS"}[verb]
            relations[predicate] += 1
            self.add(subject=self.elements[left], predicate=predicate, object=self.elements[right],
                     statement=f"Theo quan niệm ngũ hành của PT02, {left} {verb} {right}.",
                     scope="pt02_traditional_five_elements", conditions=["quan niệm truyền thống"],
                     method="directed_prose_rule", evidence=[e])
        require(relations == {"GENERATES": 5, "CONTROLS": 5}, "Incomplete Five Elements cycles")

    def selected_table(self, sid, header):
        found = [t for t in self.kb.tables.values() if t["sourceId"] == sid and t["selectionStatus"] == "SELECTED"
                 and self.cells(t, 1)[:len(header)] == header]
        require(len(found) == 1, f"Expected one selected table with heading {sid}: {header}")
        return found[0]

    @staticmethod
    def cells(t, i):
        return [c["text"] for c in t["table"]["rows"][i - 1]["cells"]]

    def color(self, element, raw, table, idx, columns, scope, role):
        name = COLOURS.get(raw, raw[:1].upper() + raw[1:])
        aliases = [raw] if raw in COLOURS else []
        # Register translations consistently even when the Vietnamese form is visited first.
        aliases = sorted(set(aliases + [en for en, vi in COLOURS.items() if vi == name]))
        color = self.entity("Color", slug(name), name, aliases)
        evidence = [self.kb.cell_evidence(table, i, columns) for i in idx]
        self.add(subject=self.elements[element], predicate="HAS_COLOR_CORRESPONDENCE", object=color,
                 statement=f"{table['sourceId']} ghi màu {name.lower()} cho hành {element} ({role}).", scope=scope,
                 conditions=["quan niệm truyền thống", role], evidence=evidence)

    def color_tables(self):
        t = self.selected_table("PT01", ["Colour"])
        elements = {english: label for label, (_, english) in ELEMENTS.items()}
        for col, (colour, element) in enumerate(zip(self.cells(t, 1)[1:], self.cells(t, 2)[1:], strict=True), 2):
            self.color(elements[element], colour, t, [1, 2], [1, col],
                       "pt01_colour_movement", "cặp Colour/Movement")
        t = self.selected_table("PT02", ["Ngũ Hành", "Màu sắc"])
        for i in range(2, 7):
            element, colours = self.cells(t, i)[:2]
            for colour in colours.split(", "):
                self.color(element, colour, t, [i], [1, 2], "pt02_element_palette", "bảng màu theo hành")

    def nap_am_tables(self):
        years_by_nap = defaultdict(set)
        t = self.selected_table("PT03", ["STT", "Can chi", "Con giáp", "Năm sinh", "Nạp âm", "Hành"])
        can_ids = set()
        for i in range(2, len(t["table"]["rows"]) + 1):
            position, can, _, year_text, nap, element = self.cells(t, i)
            years = [int(y) for y in year_text.split(", ")]
            require(int(position) == i - 1 and len(years) == 2 and years[1] - years[0] == 60,
                    f"Invalid PT03 calendar row {i}")
            can_id = self.entity("CanChi", slug(can), can)
            nap_id = self.entity("NapAm", slug(nap), nap)
            can_ids.add(can_id)
            years_by_nap[nap_id].update(years)
            self.add(subject=can_id, predicate="HAS_NAP_AM", object=nap_id,
                     statement=f"Theo bảng PT03, Can Chi {can} mang Nạp Âm {nap}.", scope="pt03_nap_am_cycle",
                     conditions=LUNAR, evidence=[self.kb.cell_evidence(t, i, [2, 5])])
            self.add(subject=can_id, predicate="HAS_REFERENCE_YEARS", value=years,
                     statement=f"PT03 liệt kê {year_text} cho Can Chi {can} theo quy ước năm của bảng.",
                     scope="pt03_nap_am_cycle", conditions=LUNAR, evidence=[self.kb.cell_evidence(t, i, [2, 4])])
            self.nap_element(nap_id, nap, element, [self.kb.cell_evidence(t, i, [5, 6])])
        t = self.selected_table("PT03", ["Hành", "6 nạp âm — nghĩa tên gọi (năm sinh)"])
        groups = set()
        for i in range(2, 7):
            element, names, colours = self.cells(t, i)
            entries = names.splitlines()
            require(len(entries) == 6, "PT03 must show six Nạp Âm per element")
            for entry in entries:
                match = re.fullmatch(r"(.+?) — (.+) \((\d{4}(?:, \d{4}){3})\)", entry)
                require(match, f"Invalid PT03 Nạp Âm entry: {entry}")
                name, _, year_text = match.groups()
                eid = self.entity("NapAm", slug(name), name)
                require(eid not in groups and years_by_nap[eid] == {int(y) for y in year_text.split(", ")},
                        f"PT03 tables disagree for {name}")
                groups.add(eid)
                self.nap_element(eid, name, element, [self.kb.cell_evidence(t, i, [1, 2])])
            for colour in colours.split(", "):
                self.color(element, colour, t, [i], [1, 3], "pt03_nap_am_own_element_palette", "màu bản mệnh")
        require(len(can_ids) == 60 and len(groups) == 30 and set(years_by_nap) == groups, "Incomplete PT03 tables")

    def nap_element(self, eid, name, element, evidence):
        self.add(subject=eid, predicate="HAS_ELEMENT", object=self.elements[element],
                 statement=f"Theo PT03, Nạp Âm {name} thuộc hành {element}.", scope="pt03_nap_am_element",
                 conditions=LUNAR, evidence=evidence)

    def style_table(self):
        t = self.selected_table("TV01", ["Phong Cách", "Chất Liệu & Màu Men"])
        for i, style in enumerate(("modern", "classic", "indochine"), 2):
            values = self.cells(t, i)
            eid = self.curated_entity(f"Style:{style}")
            require(values[0] == self.entities[eid]["name"], "Unexpected TV01 style row")
            for col, name in ((2, "men hoặc trang trí"), (3, "kiểu dáng"), (4, "vị trí")):
                value = values[col - 1]
                self.add(subject=eid, predicate="HAS_SELECTION_CRITERION", value={"criterion": name, "example": value},
                         statement=f"TV01 gợi ý {name} {value} cho bình hoa trong nội thất {values[0]}.",
                         scope="tv01_vase_style_examples", conditions=["chỉ áp dụng cho bình hoa", "tùy thẩm mỹ"],
                         kind="recommendation", evidence=[self.kb.cell_evidence(t, i, [1, col])])

    def run(self):
        self.prose_claims()
        self.color_tables()
        self.nap_am_tables()
        self.style_table()
        require(len({c["candidateId"] for c in self.candidates}) == len(self.candidates), "Duplicate candidate identity")
        return self.entities, self.candidates
