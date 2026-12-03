"""Reconcile claims and project the validated, version-isolated graph."""

from collections import Counter, defaultdict
import json
import re

from pipelines.cleaning.common import digest, json_bytes
from pipelines.chunking.corpus import require


NAMESPACE = "ceramic_shop_chatbot_domain"
SCHEMA = 1
PIPELINE = "1.0.0"

# Each predicate declares its subject and object type. Value is a literal, not an Entity.
PREDICATES = {
    "HAS_PROPERTY": ({"CeramicType", "Glaze", "ManufacturingProcess", "Usage"}, {"Value"}),
    "HAS_MATERIAL": ({"CeramicType"}, {"Material"}),
    "HAS_BASE_MATERIAL_OPTION": ({"CeramicType"}, {"Material"}),
    "VARIANT_OF": ({"CeramicType"}, {"CeramicType"}),
    "HAS_PURPOSE": ({"Glaze"}, {"Usage"}),
    "HAS_FINISH": ({"Glaze"}, {"Finish"}),
    "HAS_CARE_INSTRUCTION": ({"CeramicType", "Glaze", "Usage", "Finish"}, {"CareAction", "Value"}),
    "GUARANTEES_USE": ({"CeramicType", "Finish"}, {"Usage"}),
    "SUITABLE_FOR": ({"Finish", "Glaze"}, {"Style"}),
    "HAS_SELECTION_CRITERION": ({"Usage", "Style", "CeramicType"}, {"Value"}),
    "GENERATES": ({"Element"}, {"Element"}),
    "CONTROLS": ({"Element"}, {"Element"}),
    "HAS_COLOR_CORRESPONDENCE": ({"Element"}, {"Color"}),
    "HAS_NAP_AM": ({"CanChi"}, {"NapAm"}),
    "HAS_ELEMENT": ({"NapAm"}, {"Element"}),
    "HAS_REFERENCE_YEARS": ({"CanChi"}, {"Value"}),
    "USES_BOUNDARY": ({"Convention"}, {"Value"}),
    "DESCRIBES_METHOD": ({"Convention"}, {"Value"}),
}
EDGE_TYPES = {
    "HAS_SOURCE": ("CDKGRelease", "CDKGSource"), "HAS_CHUNK": ("CDKGSource", "CDKGChunk"),
    "SUBJECT": ("CDKGClaim", "CDKGEntity"), "OBJECT": ("CDKGClaim", "CDKGEntity"),
    "SUPPORTED_BY": ("CDKGClaim", "CDKGChunk"),
}


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def reconcile(entities, candidates, kb, review):
    groups = defaultdict(list)
    holds = []
    alias_owners = {}
    for eid, entity in entities.items():
        kind, _, spelling = eid.partition(":")
        require(kind == entity["domainType"] and bool(re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", spelling)),
                f"Invalid entity ID: {eid}")
        for alias in [entity["name"], *entity["aliases"]]:
            key = (kind, alias.casefold())
            require(key not in alias_owners or alias_owners[key] == eid, f"Ambiguous alias {alias}: {eid}")
            alias_owners[key] = eid
    for c in candidates:
        subject = entities[c["subject"]]["domainType"]
        obj = entities[c["object"]]["domainType"] if "object" in c else "Value"
        left, right = PREDICATES[c["predicate"]]
        require(subject in left and obj in right and bool(c["evidence"]) and c["statement"].strip(),
                f"Invalid claim schema: {c['candidateId']}")
        require(c["claimType"] in {"traditional", "domain", "recommendation"}
                and c["polarity"] in {"positive", "negative"}, "Invalid claim type or polarity")
        require(c["predicate"] != "GUARANTEES_USE" or c["polarity"] == "negative",
                "Guarantee unsupported by this ontology release")
        for e in c["evidence"]:
            kb.verify_evidence(e)
        if c["reviewStatus"] == "hold":
            holds.append(c)
        else:
            require(c["reviewStatus"] == "development_reviewed", "Candidate did not pass review")
            groups[c["claimId"]].append(c)
    claims = []
    duplicates = []
    scopes = defaultdict(list)
    opposites = defaultdict(set)
    for cid, rows in sorted(groups.items()):
        first = rows[0]
        base = {k: v for k, v in first.items() if k not in {
            "candidateId", "evidence", "extractionMethod", "answerConstraints", "evidenceChunkIds",
        }}
        for row in rows:
            require(all(row[key] == value for key, value in base.items()), f"Claim identity collision {cid}")
        by_evidence = {compact(e): e for row in rows for e in row["evidence"]}
        evidence = [by_evidence[key] for key in sorted(by_evidence)]
        sources = sorted({e["sourceId"] for e in evidence})
        claim = {**base, "evidence": evidence, "evidenceChunkIds": sorted({e["chunkId"] for e in evidence}),
                 "answerConstraints": sorted({x for e in evidence for x in e["answerConstraints"]}),
                 "extractionMethod": sorted({row["extractionMethod"] for row in rows}), "evidenceSourceIds": sources,
                 "candidateIds": sorted({row["candidateId"] for row in rows})}
        claims.append(claim)
        if len(rows) > 1:
            duplicates.append({"claimId": cid, "sources": sources, "candidateCount": len(rows),
                               "evidenceCount": len(evidence)})
        key = compact([first["subject"], first["predicate"], first.get("object", first.get("value"))])
        scopes[key].append(claim)
        opposites[compact([key, first["scope"], first["conditions"], first["claimType"]])].add(first["polarity"])
    require(all(len(polarities) == 1 for polarities in opposites.values()),
            "Equivalent scope with opposite polarity requires separate review")
    for h in holds:
        require(h["claimId"] not in groups, "Selected and HOLD collide at identical semantic identity")
    differences = []
    for related in scopes.values():
        sources = sorted({sid for c in related for sid in c["evidenceSourceIds"]})
        if len({c["scope"] for c in related}) > 1 and len(sources) > 1:
            differences.append({"claimIds": sorted(c["claimId"] for c in related), "sources": sources,
                                "scopes": sorted({c["scope"] for c in related}), "decision": "keep_separate"})
    used = {c["subject"] for c in claims} | {c["object"] for c in claims if "object" in c}
    published_entities = [entities[eid] for eid in sorted(used)]
    counts = Counter(e["domainType"] for e in published_entities)
    require(counts["CanChi"] == 60 and counts["NapAm"] == 30 and counts["Element"] == 5,
            "K05 entity coverage mismatch")
    predicates = Counter(c["predicate"] for c in claims)
    require(all(predicates[p] == n for p, n in {"HAS_NAP_AM": 60, "HAS_REFERENCE_YEARS": 60,
                                               "HAS_ELEMENT": 30, "GENERATES": 5, "CONTROLS": 5}.items()),
            "K05 relation coverage mismatch")
    colors = defaultdict(lambda: defaultdict(list))
    for c in claims:
        if c["predicate"] == "HAS_COLOR_CORRESPONDENCE":
            for sid in c["evidenceSourceIds"]:
                colors[c["subject"]][sid].append(c["object"])
    palette = {eid: {sid: sorted(values) for sid, values in sorted(data.items())}
               for eid, data in sorted(colors.items())}
    require(len(palette) == 5 and all(set(table) == {"PT01", "PT02", "PT03"} for table in palette.values()),
            "K05 three-source palette mismatch")
    aliases = {"approved": {e["entityId"]: e["aliases"] for e in published_entities if e["aliases"]},
               "unresolved": review["aliasReview"]}
    fusion = {
        "duplicate": duplicates,
        "alias": {"approvedForms": sum(len(a) for a in aliases["approved"].values()),
                  "entitiesWithAliases": len(aliases["approved"])},
        "complementary": {"independentlyScopedPalettes": palette, "decision": "retain_each_palette"},
        "differentScope": differences, "inconsistency": [],
        "unresolved": aliases["unresolved"],
    }
    return claims, holds, published_entities, aliases, fusion


def project_graph(kg, kb, claims, entities):
    nodes, edges = [], []

    def node(kind, uid, props, domain_label=None):
        labels = ["CDKGNode", f"CDKG{kind}"]
        if domain_label:
            labels.append(f"CDKG{domain_label}")
        key = f"{kg}/{kind}/{uid}"
        nodes.append({"key": key, "labels": labels,
                      "properties": {"key": key, "namespace": NAMESPACE, "kgVersion": kg,
                                     "kbVersion": kb.manifest["kbVersion"], **props}})
        return key

    def edge(rel, src, dst, **props):
        key = "edge-" + digest(compact([rel, src, dst]).encode())[:24]
        edges.append({"key": key, "type": rel, "from": src, "to": dst,
                      "properties": {"key": key, "namespace": NAMESPACE, "kgVersion": kg, **props}})

    root = node("Release", kg, {"id": kg, "schemaVersion": SCHEMA, "pipelineVersion": PIPELINE})
    src_keys = {}
    for sid, source in sorted(kb.sources.items()):
        source_props = {"sourceId": sid, "title": source["title"], "topics": source["topics"],
                        "rawPath": source["file"], "rawSha256": source["sha256"], "language": source["language"]}
        if source.get("sourceUrl"):
            source_props["sourceUrl"] = source["sourceUrl"]
        src_keys[sid] = node("Source", sid, source_props)
        edge("HAS_SOURCE", root, src_keys[sid])
    chunk_keys = {}
    for cid in sorted({cid for claim in claims for cid in claim["evidenceChunkIds"]}):
        chunk = kb.chunks[cid]
        sid = chunk["sourceId"]
        chunk_keys[cid] = node("Chunk", cid, {
            "chunkId": cid, "sourceId": sid, "headingPath": chunk["headingPath"], "topics": chunk["topics"],
            "contentSha256": chunk["contentSha256"], "text": chunk["text"], "contextText": chunk["contextText"],
            "recordIds": chunk["recordIds"], "contextRecordIds": chunk["contextRecordIds"],
        })
        edge("HAS_CHUNK", src_keys[sid], chunk_keys[cid])
    entity_keys = {e["entityId"]: node("Entity", e["entityId"], e, e["domainType"]) for e in entities}
    for claim in claims:
        props = {k: claim[k] for k in ("claimId", "predicate", "statement", "scope", "conditions",
                                       "answerConstraints", "claimType", "evidenceSourceIds", "polarity",
                                       "extractionMethod", "reviewStatus", "knowledgeVerification")}
        if "value" in claim:
            props["valueJson"] = compact(claim["value"])
        key = node("Claim", claim["claimId"], props)
        edge("SUBJECT", key, entity_keys[claim["subject"]])
        if "object" in claim:
            edge("OBJECT", key, entity_keys[claim["object"]])
        for cid in claim["evidenceChunkIds"]:
            evidence = [e for e in claim["evidence"] if e["chunkId"] == cid]
            edge("SUPPORTED_BY", key, chunk_keys[cid], evidenceJson=compact(evidence),
                 sourceId=kb.chunks[cid]["sourceId"], recordIds=sorted({e["recordId"] for e in evidence}),
                 locatorsJson=compact([e["location"] for e in evidence]))
    validate_graph(nodes, edges, kg, kb.manifest["kbVersion"])
    return sorted(nodes, key=lambda n: n["key"]), sorted(edges, key=lambda e: e["key"])


def validate_graph(nodes, edges, kg, kb_version):
    by_id = {n["key"]: n for n in nodes}
    require(len(nodes) == len(by_id) and len(edges) == len({e["key"] for e in edges}),
            "Duplicate node or edge ID")
    outgoing, incoming = defaultdict(Counter), defaultdict(Counter)
    for edge in edges:
        a, b = edge["from"], edge["to"]
        rel = edge["type"]
        left, right = EDGE_TYPES[rel]
        require(a in by_id and b in by_id and left in by_id[a]["labels"] and right in by_id[b]["labels"]
                and edge["properties"]["kgVersion"] == kg and edge["properties"]["namespace"] == NAMESPACE
                and edge["properties"]["key"] == edge["key"], "Invalid or cross-version edge")
        outgoing[a][rel] += 1
        incoming[b][rel] += 1
        if rel == "SUPPORTED_BY":
            ev = json.loads(edge["properties"]["evidenceJson"])
            require(bool(ev) and all(item["chunkId"] == by_id[b]["properties"]["chunkId"] and
                                     item["sourceId"] == by_id[b]["properties"]["sourceId"] for item in ev),
                    "Invalid graph evidence edge")
    for key, node in by_id.items():
        props = node["properties"]
        require(props["kgVersion"] == kg and props["kbVersion"] == kb_version and props["namespace"] == NAMESPACE
                and props["key"] == key and key.startswith(f"{kg}/"), "Invalid or cross-version node")
        if "CDKGClaim" in node["labels"]:
            require(outgoing[key]["SUBJECT"] == 1 and outgoing[key]["SUPPORTED_BY"] > 0
                    and outgoing[key]["OBJECT"] == int("valueJson" not in props)
                    and props["reviewStatus"] == "development_reviewed", f"Invalid claim node: {key}")
        if "CDKGChunk" in node["labels"]:
            require(incoming[key]["HAS_CHUNK"] == 1 and incoming[key]["SUPPORTED_BY"] > 0,
                    f"Unowned or unused chunk: {key}")
