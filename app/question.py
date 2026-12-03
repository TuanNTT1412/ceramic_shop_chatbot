"""Public entry point for intent analysis and bounded, read-only retrieval."""

import json
import os
import re

from neo4j.exceptions import DriverError, Neo4jError
import psycopg

from pipelines.database_config import load_database_env
from pipelines.product_graph.catalog import postgres, read_catalog
from pipelines.product_graph.neo4j_io import neo4j_session
from pipelines.vector_index.domain import current_release
from pipelines.vector_index.policy import chunk_rows

from .catalog_retrieval import mapped_evidence, search_products
from .conversation import apply_turn, live_target
from .embedding import EmbeddingReleaseError, get_encoder
from .embedding_text import policy_sections
from .intent_llm import IntentUnavailable, classify
from .knowledge_retrieval import (LexicalIndex, domain_lexical, evidence_row, feng_shui, fuse,
                                  related_claims)
from .query_analysis import GREETING, analyze_question, fold
from .retrieval import current_policies, search_domain_chunks, search_policy_chunks

TOPICS = {"knowledge": {"K01"}, "care": {"K02"}, "style": {"K03"}, "selection": {"K04"}, "feng_shui": {"K05"}}
VECTOR_ERRORS = (DriverError, Neo4jError, EmbeddingReleaseError, OSError, RuntimeError, ImportError, ValueError)
GRAPH_ERRORS = (DriverError, Neo4jError, ValueError)


def topic_query(question, intent):
    from .query_analysis import ROUTES

    clauses = re.split(r"[,;.!?]|\s+(?:và|đồng thời|ngoài ra)\s+", question, flags=re.I)
    matched = [s.strip() for s in clauses if re.search(ROUTES[intent], fold(s))]
    # Preserve the object from the full question when a follow-on clause only names the task.
    if matched and all(len(s.split()) >= 6 for s in matched):
        return " ".join(matched)
    return question


def knowledge(question, analysis, release, exact_claims, structured_lookup=False):
    rows = {}
    statuses = {}
    kg, _, checksum, chunks = release
    entities = analysis["entities"]
    aliases = [r["name"] for r in entities if r["kind"] in ("domain", "attribute")]
    for intent in analysis["intents"]:
        if intent not in TOPICS:
            continue
        allowed = {k for k, row in chunks.items() if TOPICS[intent].intersection(row["topics"])}
        if intent == "feng_shui" and structured_lookup:
            # Exact calendar evidence comes exclusively from versioned graph claims.
            selected = fuse([("graph", 1.5, [r for r in exact_claims if r["chunkId"] in chunks])])[:5]
            for item in selected:
                rows[item["chunkId"]] = evidence_row(release, item["chunkId"]) | item | {"intents": [intent]}
            continue
        query = topic_query(question, intent)
        lexical = domain_lexical(kg.version, checksum).search(query, aliases, allowed=allowed)
        try:
            dense = [r for r in search_domain_chunks(query, 24) if r["chunkId"] in allowed][:10]
            statuses["domainDense"] = "ok"
        except VECTOR_ERRORS:
            dense = []
            statuses["domainDense"] = "unavailable"
        try:
            graph = exact_claims if intent == "feng_shui" else related_claims(kg.version, entities, intent)
            graph = [r for r in graph if r["chunkId"] in allowed]
            statuses["domainGraph"] = "ok"
        except GRAPH_ERRORS:
            graph = []
            statuses["domainGraph"] = "unavailable"
        dense_supported = []
        lexical_ids = {r["chunkId"] for r in lexical}
        for hit in dense:
            if hit["chunkId"] in lexical_ids or hit["score"] >= 0.80:
                dense_supported.append(hit)
        ranked = fuse([("lexical", 1, lexical), ("dense", 1, dense_supported), ("graph", 1.2, graph)])
        for item in ranked[:3]:
            key = item["chunkId"]
            if key not in rows:
                rows[key] = evidence_row(release, key) | item | {"intents": [intent]}
            else:
                row = rows[key]
                row["intents"].append(intent)
                row["rrf"] = max(row["rrf"], item["rrf"])
                row["channels"].update(item["channels"])
                extra = [c for c in item["claims"] if c not in row["claims"]]
                row["claims"].extend(extra[:8 - len(row["claims"])])
        statuses["domainLexical"] = "ok"
    # One leading item per requested knowledge intent, then rank shared and supporting evidence.
    ranked = sorted(rows.values(), key=lambda r: (-r["rrf"], r["chunkId"]))
    leading = {}
    for row in ranked:
        for intent in row["intents"]:
            leading.setdefault(intent, row["chunkId"])
    keys = set(leading.values())
    ranked.sort(key=lambda r: (r["chunkId"] not in keys, -r["rrf"], r["chunkId"]))
    return ranked[:7], statuses


def policy_evidence(question, codes):
    from urllib.parse import quote

    try:
        live = current_policies()
        requested = [row for row in live if not codes or row["code"] in codes]
        missing = sorted(set(codes) - {r["code"] for r in requested})
        if not requested:
            return [], missing, "unpublished"
        try:
            rows = chunk_rows(requested, get_encoder())
        except VECTOR_ERRORS:
            rows = {}
            for r in policy_sections(requested):
                key, code = r["chunkId"], r["sourceId"]
                rows[key] = ({"chunkId": key, "policyCode": code, "publishedAt": r["publishedAt"],
                              "headingPath": r["headingPath"], "text": r["text"],
                              **r["locator"], "publicationSha256": r["publicationSha256"],
                              "url": "/policies/" + quote(code, safe="")}, None)
        docs = {key: {"headingPath": row["headingPath"], "text": row["text"], "contextText": ""}
                for key, (row, _) in rows.items()}
        lexical = LexicalIndex(docs).search(question)
        try:
            dense = [r for r in search_policy_chunks(question, min(100, max(12, len(rows))))
                     if r["chunkId"] in rows and r["publishedAt"] == rows[r["chunkId"]][0]["publishedAt"]]
            status = "ok" if not dense or dense[0]["retrieval"] == "neo4j" else "postgresql_fallback"
        except VECTOR_ERRORS + (psycopg.Error,):
            dense, status = [], "postgresql_lexical"
        if current_policies() != live:
            return [], [], "changed_retry"
        # Every explicitly requested public code gets at least one citation where its content exists.
        ranked = fuse([("lexical", 1, lexical), ("dense", 1, dense)])
        if codes:
            ranked.extend({"chunkId": key, "rrf": 0, "channels": {}, "claims": []}
                          for key in rows if key not in {r["chunkId"] for r in ranked})
        selected = []
        for code in codes:
            first = next((r for r in ranked if rows[r["chunkId"]][0]["policyCode"] == code), None)
            if first:
                selected.append(first)
        selected.extend(r for r in ranked if r not in selected)
        return [{k: v for k, v in rows[r["chunkId"]][0].items()
                 if k not in {"embeddingModel", "encodingVersion", "embeddingDimension", "embeddingContentHash",
                              "modelRevision"}} | {k: r[k] for k in ("rrf", "channels")} for r in selected[:5]], missing, status
    except (psycopg.Error, ValueError, OSError):
        return [], [], "unavailable"


def build_context(question, *, mode=None, conversation=None):
    """Resolve a single question into a JSON-serializable context for a future answer generator."""
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 1500:
        raise ValueError("Question must contain 1–1500 characters")
    question = question.strip()
    load_database_env()
    mode = mode or os.environ.get("INTENT_MODE", "hybrid")
    if mode not in ("hybrid", "rule", "llm"):
        raise ValueError("INTENT_MODE must be hybrid, rule or llm")
    if conversation is not None and not isinstance(conversation, dict):
        raise ValueError("Conversation context must be a mapping")
    if re.fullmatch(GREETING, fold(question)):
        return {"question": question, "status": "greeting", "analysis": {"intents": ["greeting"], "method": "rule"}}

    reference = question
    turn = conversation.get("turn") if conversation else None
    if conversation and re.search(r"\b(loai nay|mau nay|loai do|mau do|san pham nay)\b", fold(question)):
        subject = conversation.get("subject")
        if isinstance(subject, str) and 0 < len(subject) <= 180:
            reference += "\nĐối tượng đang trao đổi: " + subject
    release = current_release()
    kg = release[0]
    preliminary = analyze_question(reference, kg, mode="rule")
    only_public_policy = preliminary["intents"] == ["policy"] and len(reference.split()) <= 13
    only_knowledge = (len(preliminary["intents"]) == 1 and preliminary["intents"][0] in TOPICS
                      and not re.search(r"\b(tim|mua|goi y|tu van|cho minh|muon|co|chon|hop|con)\b", fold(reference)))
    context = {"question": question, "status": "no_evidence", "sources": {}}
    if reference != question:
        context["resolvedQuestion"] = reference
    proposal = None

    def classify_once(text):
        nonlocal proposal
        if proposal is None:
            try:
                proposal = classify(text)
            except IntentUnavailable as exc:
                proposal = exc
        if isinstance(proposal, IntentUnavailable):
            raise proposal
        return proposal

    if not turn and (only_public_policy or only_knowledge):
        analysis = analyze_question(reference, kg, mode=mode, classifier=classify_once)
        if "product" not in analysis["intents"]:
            return route(context, reference, analysis, release)
    try:
        with postgres() as conn:
            catalog = read_catalog(conn)
            if turn and turn.get("purpose") == "care":
                pair = live_target(catalog, turn["target"])
                if pair is not None:
                    reference = reference + "\nĐối tượng đang trao đổi: " + pair[0]["name"]
                    context["resolvedQuestion"] = reference
            analysis = analyze_question(reference, kg, catalog, mode=mode,
                                        classifier=classify_once, followup=turn)
            if turn and "clarificationReasons" in analysis:
                apply_turn(conn, catalog, analysis, turn)
            return route(context, reference, analysis, release, conn, catalog)
    except (psycopg.Error, OSError):
        context["sources"]["catalog"] = "unavailable"
        analysis = analyze_question(reference, kg, mode=mode, classifier=classify_once, followup=turn)
        if turn and (turn.get("target") or turn.get("targets")) and "clarificationReasons" in analysis:
            analysis["clarificationReasons"].append("Chưa thể xác minh sản phẩm đang được nhắc tới.")
        return route(context, reference, analysis, release)


def route(context, question, analysis, release, conn=None, catalog=None):
    sources = context["sources"]
    context["analysis"] = analysis
    intents = set(analysis["intents"])
    if intents & {"greeting", "out_of_scope"}:
        context["status"] = "greeting" if "greeting" in intents else "out_of_scope"
        return context
    kg = release[0]
    analysis["kgVersion"] = kg.version
    reasons = analysis["clarificationReasons"]
    exact, palette = [], []
    structured = False
    if "feng_shui" in intents:
        structured = bool(analysis["birthYear"] or any(r.get("type") in ("CanChi", "NapAm", "Element")
                                                       for r in analysis["entities"]))
        if not structured and re.search(r"menh|tuoi|nam sinh", fold(question)):
            reasons.append("Vui lòng cho biết ngày sinh dương lịch, Can Chi hoặc Nạp Âm.")
        if (structured or re.search(r"tuong sinh|tuong khac|\bmau\b", fold(question))) and not any(
                "Ngày sinh" in s or "ngày sinh dương lịch" in s for s in reasons):
            try:
                with neo4j_session() as session:
                    exact, palette, calendar, issue = session.execute_read(feng_shui, kg.version, analysis, question)
                sources["fengShui"] = issue or "ok"
                context["fengShui"] = {"basis": "traditional", "calendar": calendar,
                                      "claims": exact[:18], "paletteEntityIds": palette}
                if issue:
                    reasons.append("Chưa thể đối chiếu thông tin năm sinh, Can Chi hoặc Nạp Âm với bảng PT03.")
            except GRAPH_ERRORS:
                sources["fengShui"] = "unavailable"
        elif structured:
            sources["fengShui"] = "needs_clarification"

    knowledge_hits, statuses = knowledge(question, analysis, release, exact, structured)
    sources.update(statuses)
    if knowledge_hits:
        context["knowledgeEvidence"] = knowledge_hits
    if "policy" in intents:
        hits, missing, status = policy_evidence(question, analysis["policyCodes"])
        sources["policy"] = status
        if hits:
            context["policyEvidence"] = hits
        if missing:
            context["unpublishedPolicyCodes"] = missing
            context["policyNote"] = "Chưa có chính sách công khai đã xác nhận. Vui lòng liên hệ cửa hàng."

    if "product" in intents:
        if reasons:
            sources["product"] = "needs_clarification"
        elif structured and not palette and re.search(r"hop menh|phong thuy|tuoi|menh", fold(question)):
            sources["product"] = "missing_verified_palette"
        elif conn is None:
            sources["product"] = "unavailable"
        else:
            products, kg_status = search_products(conn, catalog, analysis, palette)
            if analysis.get("targetOrder"):
                positions = {key: index for index, key in enumerate(analysis["targetOrder"])}
                products.sort(key=lambda row: positions.get(row["variantId"], len(positions)))
            sources["productGraph"] = kg_status
            sources["product"] = "ok" if products else "no_matching_product"
            context["products"] = products
            if products and intents.intersection({"knowledge", "care", "style", "selection"}):
                try:
                    refs = mapped_evidence(products[0], analysis)
                    if refs:
                        context["productAttributeEvidence"] = [
                            {**r, "locators": json.loads(r["locators"]),
                             "productId": products[0]["productId"], "variantId": products[0]["variantId"]}
                            for r in refs
                        ]
                except GRAPH_ERRORS:
                    sources["productAttributeGraph"] = "unavailable"
            if analysis.get("compare"):
                matched = {x for row in products for x in (row["productId"], row["variantId"])}
                context["unmatchedComparisonIds"] = [r["id"] for r in analysis["productFilters"]
                                                      if r["kind"] in ("product", "variant") and r["id"] not in matched]
    analysis["needsClarification"] = bool(reasons)
    if reasons:
        context["status"] = "needs_clarification"
    elif any(context.get(key) for key in ("knowledgeEvidence", "policyEvidence", "products")) or exact:
        context["status"] = "ok"
    elif sources.get("product") == "no_matching_product":
        context["status"] = "no_matching_product"
    elif context.get("unpublishedPolicyCodes"):
        context["status"] = "unpublished_policy"
    return context
