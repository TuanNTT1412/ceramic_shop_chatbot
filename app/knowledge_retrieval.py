"""Lexical search, ranked evidence fusion and live Domain KG claims."""

from collections import Counter
from datetime import date
from functools import lru_cache
from math import log
import json
import re

from pipelines.knowledge_graph.graph import NAMESPACE
from pipelines.product_graph.neo4j_io import neo4j_session
from pipelines.vector_index.domain import current_release

from .embedding_text import embedding_text
from .lunar_year import lunar_year, tet
from .query_analysis import fold, phrase, words

CLAIMS = """
MATCH (subject:CDKGEntity {namespace:$ns,kgVersion:$version})<-[:SUBJECT]-
      (claim:CDKGClaim {namespace:$ns,kgVersion:$version})
OPTIONAL MATCH (claim)-[:OBJECT]->(object:CDKGEntity {namespace:$ns,kgVersion:$version})
WITH subject, claim, object
WHERE (subject.entityId IN $subjects OR object.entityId IN $objects OR $anyEntity)
  AND (size($predicates)=0 OR claim.predicate IN $predicates)
  AND ($year IS NULL OR claim.valueJson IN $yearValues)
MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk {namespace:$ns,kgVersion:$version})
      <-[:HAS_CHUNK]-(source:CDKGSource {namespace:$ns,kgVersion:$version})
RETURN claim.claimId AS claimId, claim.predicate AS predicate, claim.statement AS statement,
       claim.claimType AS claimType, claim.scope AS scope, claim.conditions AS conditions,
       claim.polarity AS polarity, claim.answerConstraints AS answerConstraints,
       claim.valueJson AS valueJson, subject.entityId AS subjectId, object.entityId AS objectId,
       subject.name AS subjectName, object.name AS objectName,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY CASE WHEN subject.entityId IN $subjects THEN 0 ELSE 1 END,
         claim.claimId, source.sourceId, chunk.chunkId
LIMIT $limit
"""

STOP = set("va la cua co duoc nao the nao gi cho trong voi mot nhung khi o toi ban cac tu ve nhu de khong nen the am".split())


class LexicalIndex:
    def __init__(self, rows):
        self.rows = rows
        self.terms = {}
        counts = Counter()
        for key, value in rows.items():
            text = words(embedding_text(value))
            freq = Counter(text.split())
            self.terms[key] = (text, freq)
            counts.update(freq.keys())
        self.idf = {t: log(1 + (len(rows) - n + 0.5) / (n + 0.5)) for t, n in counts.items()}
        self.average = sum(sum(freq.values()) for _, freq in self.terms.values()) / max(1, len(rows))

    def search(self, query, aliases=(), limit=10, allowed=None):
        terms = set(words(query).split()) - STOP
        aliases = {words(a) for a in aliases if words(a)}
        for term in aliases:
            terms.update(set(term.split()) - STOP)
        rows = []
        for key, (body, counts) in self.terms.items():
            if allowed is not None and key not in allowed:
                continue
            length = sum(counts.values())
            penalty = 1.2 * (0.25 + 0.75 * length / max(1, self.average))
            score = sum(self.idf[t] * counts[t] * 2.2 / (counts[t] + penalty)
                        for t in sorted(terms & counts.keys()))
            score += sum(1.5 for a in aliases if len(a.split()) > 1 and phrase(body, a))
            if score > 0:
                rows.append({"chunkId": key, "score": score})
        return sorted(rows, key=lambda r: (-r["score"], r["chunkId"]))[:limit]


@lru_cache(maxsize=4)
def domain_lexical(kg_version, checksum):
    release = current_release()
    if (release[0].version, release[2]) != (kg_version, checksum):
        raise ValueError("KB release changed during lexical initialization")
    return LexicalIndex(release[3])


def evidence_row(release, chunk_id):
    kg, version, _, chunks = release
    row = chunks[chunk_id]
    src = next((n["properties"] for n in kg.nodes
                if "CDKGSource" in n["labels"] and n["properties"]["sourceId"] == row["sourceId"]), {})
    source = {k: src[k] for k in ("sourceId", "title", "rawPath", "sourceUrl") if k in src}
    return {
        "chunkId": chunk_id, "source": source or {"sourceId": row["sourceId"]},
        "kbVersion": version, "kgVersion": kg.version, "headingPath": row["headingPath"],
        "text": row["text"], "contextText": row["contextText"],
        "locator": [{k: v for k, v in segment.items() if k != "text"} for segment in row["segments"]],
        "contextLocator": [{k: v for k, v in segment.items() if k != "text"} for segment in row["contextSegments"]],
        "scope": row["scope"],
        "answerConstraints": row["answerConstraints"],
    }


def fuse(channels):
    grouped = {}
    for name, weight, hits in channels:
        seen = set()
        for rank, hit in enumerate(hits, 1):
            key = hit["chunkId"]
            item = grouped.setdefault(key, {"chunkId": key, "rrf": 0, "channels": {}, "claims": []})
            if "claimId" in hit and len(item["claims"]) < 8 and hit not in item["claims"]:
                item["claims"].append(hit)
            if key not in seen:
                seen.add(key)
                item["channels"][name] = {"rank": rank, "score": hit.get("score")}
                item["rrf"] += weight / (30 + rank)
    return sorted(grouped.values(), key=lambda r: (-r["rrf"], r["chunkId"]))


def claims(tx, version, *, subjects=(), objects=(), predicates=(), all_entities=False, year=None, limit=26):
    year_values = [f"[{year-60},{year}]", f"[{year},{year+60}]"] if year is not None else []
    rows = tx.run(CLAIMS, ns=NAMESPACE, version=version, subjects=list(subjects), objects=list(objects),
                  predicates=list(predicates), anyEntity=all_entities, year=year, yearValues=year_values, limit=limit).data()
    for row in rows:
        if row["valueJson"] is not None:
            row["value"] = json.loads(row["valueJson"])
        del row["valueJson"]
        row["locators"] = json.loads(row["locators"])
    return rows


def related_claims(version, entities, intent):
    ids = {r["id"] for r in entities if r["kind"] == "domain"}
    ids.update(r["domainId"] for r in entities if r.get("domainId"))
    if not ids:
        return []
    predicates = {
        "care": ("HAS_CARE_INSTRUCTION", "GUARANTEES_USE"),
        "style": ("SUITABLE_FOR", "HAS_SELECTION_CRITERION", "HAS_FINISH"),
        "selection": ("HAS_SELECTION_CRITERION", "HAS_PURPOSE", "SUITABLE_FOR"),
    }.get(intent, ())
    with neo4j_session() as session:
        return session.execute_read(claims, version, subjects=sorted(ids), objects=sorted(ids), predicates=predicates)


def feng_shui(tx, version, analysis, question):
    seeds = {}
    for row in analysis["entities"]:
        if row["kind"] == "domain" and row["type"] in ("CanChi", "NapAm", "Element"):
            seeds.setdefault(row["type"], set()).add(row["id"])
    year, birthday = analysis["birthYear"], analysis["birthDate"]
    rationale = None
    result = []
    if year is not None:
        if birthday:
            day = date.fromisoformat(birthday)
            lunar = lunar_year(day)
            rationale = {"lunarYear": lunar, "tet": tet(year).isoformat(), "calendar": "VN UTC+7"}
        else:
            lunar = year
            rationale = {"lunarYear": year, "assumption": "Tạm tính từ Tết âm lịch. Cần ngày sinh dương lịch để xác định chính xác."}
        if not 1924 <= lunar <= 2043:
            return [], [], rationale, "outside_reference_years"
        years = claims(tx, version, predicates=("HAS_REFERENCE_YEARS",), all_entities=True, year=lunar)
        mapped = {r["subjectId"] for r in years}
        if not mapped or seeds.get("CanChi") and mapped != seeds["CanChi"]:
            return [], [], rationale, "conflicting_or_missing_birth_evidence"
        seeds["CanChi"] = mapped
        result.extend(years)
    can = seeds.get("CanChi", set())
    nap = seeds.get("NapAm", set())
    if can:
        links = claims(tx, version, subjects=sorted(can), predicates=("HAS_NAP_AM",))
        inferred = {r["objectId"] for r in links}
        if nap and nap != inferred:
            return [], [], rationale, "conflicting_feng_shui_entities"
        nap = inferred
        result.extend(links)
    element = seeds.get("Element", set())
    if nap:
        links = claims(tx, version, subjects=sorted(nap), predicates=("HAS_ELEMENT",))
        inferred = {r["objectId"] for r in links}
        if element and not inferred <= element:
            return [], [], rationale, "conflicting_feng_shui_entities"
        element = inferred
        result.extend(links)
    colors = []
    if element:
        relations = claims(tx, version, subjects=sorted(element), predicates=("GENERATES", "CONTROLS"), limit=15)
        palette = claims(tx, version, subjects=sorted(element), predicates=("HAS_COLOR_CORRESPONDENCE",), limit=60)
        result.extend(relations)
        if ("product" in analysis["intents"] or re.search(r"mau|hop menh|menh", fold(question))):
            result.extend(palette)
            colors = sorted({r["objectId"] for r in palette if r["polarity"] == "positive"})
    elif not (can or nap):
        q = fold(question)
        predicates = [predicate for term, predicate in (("tuong sinh", "GENERATES"), ("tuong khac", "CONTROLS"),
                      ("mau", "HAS_COLOR_CORRESPONDENCE")) if term in q]
        if predicates:
            result.extend(claims(tx, version, predicates=predicates, all_entities=True, limit=18))
    return result, colors, rationale, None
