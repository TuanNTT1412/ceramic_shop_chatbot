"""Public entry point for intent analysis and bounded, read-only retrieval."""

import json
import os
import re

from neo4j.exceptions import DriverError, Neo4jError

from pipelines.database_config import load_database_env
from pipelines.commerce import BusinessDataError, catalog_snapshot
from pipelines.product_graph.neo4j_io import neo4j_session
from pipelines.vector_index.domain import current_release
from pipelines.vector_index.policy import chunk_rows

from .catalog_retrieval import mapped_evidence, search_products
from .conversation import PENDING_REPLY, POLICY_TOPIC, apply_turn, birth_parts, fill_birth, intent_context, live_target
from .embedding import EmbeddingReleaseError, get_encoder
from .embedding_text import policy_sections
from .intent_llm import IntentUnavailable, classify
from .knowledge_retrieval import (LexicalIndex, domain_lexical, evidence_row, feng_shui, fuse,
                                  related_claims)
from .llm_provider import ProviderError, provider
from .query_analysis import GREETING, analyze_question, birth, fold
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
            status = "ok" if not dense or dense[0]["retrieval"] == "neo4j" else "policy_fallback"
        except VECTOR_ERRORS + (BusinessDataError,):
            dense, status = [], "policy_lexical"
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
    except (BusinessDataError, ValueError, OSError):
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

    conversation = conversation or {}
    state = conversation.get("state") or {}
    turn = conversation.get("turn", {})
    reference = question
    if re.search(r"\b(loai nay|mau nay|loai do|mau do|san pham nay)\b", fold(question)):
        subject = conversation.get("subject")
        if isinstance(subject, str) and 0 < len(subject) <= 180:
            reference += "\nĐối tượng đang trao đổi: " + subject
    release = current_release()
    kg = release[0]
    context = {"question": question, "status": "no_evidence", "sources": {}}
    proposal = None
    if mode != "rule":
        try:
            proposal = classify(question, intent_context({} if turn.get("reset") else state))
        except IntentUnavailable as exc:
            proposal = exc
        except ProviderError as exc:
            if (mode != "hybrid" or exc.reason not in {"invalid_output", "provider_unavailable"}
                    or provider() != "google"):
                raise
            # Use only the explicit question here so prior turns cannot
            # supply a missing policy topic when Gemini fails.
            rule = analyze_question(question, kg, mode="rule")
            if (rule["intents"] != ["policy"] or rule["needsClarification"]
                    or len(rule["policyCodes"]) != 1):
                raise
            proposal = IntentUnavailable(exc.reason)

    def classify_once(_):
        if isinstance(proposal, IntentUnavailable):
            raise proposal
        return proposal

    pending = state.get("pending") or {}
    if not pending and state.get("history") and state["history"][-1].get("status") == "needs_clarification":
        previous = state["history"][-1]
        pending = {"question": previous.get("question"), "intents": previous.get("intents", [])}
    if turn.get("resumePending"):
        return context | {"demand": pending["question"], "missingSlots": pending.get("missingSlots", []),
                          "status": "needs_clarification",
                          "analysis": {"intents": pending["intents"], "clarificationReasons": pending["reasons"]}}
    has_proposal = isinstance(proposal, dict)
    continuation = bool(not turn.get("reset") and (turn or has_proposal and proposal["continuation"]))
    active_intents = pending.get("intents") or state.get("intents") or []
    q = fold(question)
    if re.search(POLICY_TOPIC, q) and active_intents and "policy" not in active_intents:
        continuation = False
    feng_active = "feng_shui" in active_intents and not (turn.get("reset") or re.search(POLICY_TOPIC, q))
    personal_request = bool(re.search(r"\b(?:menh|nap am|can chi|phong thuy|nam sinh|ngay sinh)\b", q))
    allow_bare_year = feng_active and bool(pending)
    supplied_birth = birth_parts(question, allow_bare_year=allow_bare_year) if (
        personal_request or feng_active and (len(q.split()) <= 9 or re.search(r"\bsinh\b", q))) else {}
    explicit_element = re.fullmatch(r"(?:toi |minh )?(?:thuoc )?(?:menh )?(kim|moc|thuy|hoa|tho)[.!?]*", q)
    if feng_active and explicit_element:
        reference = "mệnh " + explicit_element[1]
        context["birthSlots"] = {}
        turn["intents"] = active_intents
        if state.get("search"):
            turn["inherit"] = state["search"]
        continuation = True
    elif supplied_birth or (feng_active and (turn.get("inherit") or continuation and pending)):
        previous_birth = state.get("birth", {}) if feng_active else {}
        if supplied_birth or previous_birth:
            slots, missing, clarification = fill_birth(previous_birth, supplied_birth)
            context["birthSlots"] = slots
            if supplied_birth and re.search(r"\b(?:am lich|lich am)\b", q):
                context["birthSlots"] = previous_birth
                missing = ["birthDay", "birthMonth", "birthYear"]
                clarification = "Bạn cho mình ngày sinh dương lịch để đối chiếu với lịch âm nhé."
            if feng_active:
                turn["intents"] = active_intents
                if state.get("search"):
                    turn["inherit"] = state["search"]
                continuation = True
            if clarification:
                intents = active_intents if feng_active else (["feng_shui", "product"] if re.search(r"\b(tim|chon|goi y)\b", q) else ["feng_shui"])
                return context | {"demand": state.get("purpose") or question, "missingSlots": missing,
                                  "status": "needs_clarification",
                                  "analysis": {"intents": intents, "clarificationReasons": [clarification]}}
            if feng_active:
                reference += "\nSinh ngày " + slots["birthDate"]
    if feng_active and turn.get("inherit"):
        turn["intents"] = active_intents
        if not context.get("birthSlots") and state.get("fengSubject") and not explicit_element:
            reference += "\n" + state["fengSubject"]
    if pending.get("question") and not turn.get("reset") and not turn.get("intents"):
        try:
            supplied_birth = bool(birth(fold(question), True)[0])
        except ValueError:
            supplied_birth = True
        element = re.fullmatch(r"(?:toi |minh )?(?:thuoc )?(?:menh )?(kim|moc|thuy|hoa|tho)[.!?]*", fold(question))
        feng_reply = "feng_shui" in pending.get("intents", ()) and (supplied_birth or element)
        if continuation or feng_reply or PENDING_REPLY.fullmatch(fold(question)):
            reply = "mệnh " + element[1] if feng_reply and element else question
            reference = pending["question"] + "\n" + reply
            continuation = True
            # The model sees the latest reply, but routing must retain the pending task.
            if has_proposal:
                inherited = set(pending.get("intents", ())) | set(proposal["intents"])
                proposal = {**proposal, "intents": sorted(inherited - {"greeting", "out_of_scope"}) or proposal["intents"],
                            "needsClarification": False}
    if has_proposal and proposal["continuation"] and not turn and not pending and state.get("search") and "product" in proposal["intents"]:
        turn["inherit"] = state["search"]
    if turn.get("inherit") and not turn.get("intents"):
        turn["intents"] = [i for i in active_intents if i in ("product", "selection", "style")]
    demand = (state.get("purpose") or pending.get("question") or question) if continuation else question
    context.update(demand=demand,
                   continuation=continuation, newTopic=bool(state.get("purpose") and not continuation))
    if reference != question:
        context["resolvedQuestion"] = reference
    elif continuation and has_proposal and proposal["resolvedQuestion"]:
        context["resolvedQuestion"] = proposal["resolvedQuestion"]
    if turn.get("clarify"):
        return context | {"status": "needs_clarification", "analysis": {"intents": active_intents,
                          "clarificationReasons": [turn["clarify"]]},
                          "missingSlots": ["comparisonTargets"] if "comparisonTargets" in turn else ["reference"]}
    preliminary = analyze_question(reference, kg, mode=mode, classifier=classify_once, followup=turn)
    if pending.get("reasons") and not turn.get("reset") and not preliminary["intents"]:
        return context | {"demand": pending["question"], "missingSlots": pending.get("missingSlots", []),
                          "status": "needs_clarification",
                          "analysis": {"intents": pending["intents"], "clarificationReasons": pending["reasons"]}}
    if "product" not in preliminary["intents"] and not turn.get("target") and not turn.get("targets"):
        return route(context, reference, preliminary, release)
    try:
        catalog = catalog_snapshot()
        if turn and turn.get("purpose") == "care":
            pair = live_target(catalog, turn["target"])
            if pair is not None:
                reference = reference + "\nĐối tượng đang trao đổi: " + pair[0]["name"]
                context["resolvedQuestion"] = reference
        analysis = analyze_question(reference, kg, catalog, mode=mode,
                                    classifier=classify_once, followup=turn)
        if turn and "clarificationReasons" in analysis:
            apply_turn(catalog, analysis, turn)
        return route(context, reference, analysis, release, catalog)
    except (BusinessDataError, OSError):
        context["sources"]["catalog"] = "unavailable"
        analysis = analyze_question(reference, kg, mode=mode, classifier=classify_once, followup=turn)
        if turn and (turn.get("target") or turn.get("targets")) and "clarificationReasons" in analysis:
            analysis["clarificationReasons"].append("Chưa thể xác minh sản phẩm đang được nhắc tới.")
        return route(context, reference, analysis, release)


def route(context, question, analysis, release, catalog=None):
    sources = context["sources"]
    context["analysis"] = analysis
    intents = set(analysis["intents"])
    if intents & {"greeting", "out_of_scope"}:
        context["status"] = "greeting" if "greeting" in intents else "out_of_scope"
        return context
    kg = release[0]
    analysis["kgVersion"] = kg.version
    reasons = analysis["clarificationReasons"]
    if intents == {"policy"} and not analysis["policyCodes"]:
        reasons.append("Bạn muốn hỏi về giao hàng, thanh toán, đổi trả hay đặt và hủy đơn?")
        context["missingSlots"] = ["policyTopic"]
    exact, palette = [], []
    structured = False
    personal_feng = False
    if "feng_shui" in intents:
        seeds = {kind: {r["id"] for r in analysis["entities"] if r.get("type") == kind}
                 for kind in ("CanChi", "NapAm", "Element")}
        structured = bool(analysis["birthYear"] or any(seeds.values()))
        personal_feng = "product" in intents or bool(re.search(r"\b(?:menh|tuoi|nam sinh)\b", fold(question)))
        if personal_feng and not structured:
            context["missingSlots"] = ["element_or_birth_date"]
            reasons.append("Bạn thuộc mệnh gì? Nếu chưa biết, bạn có thể cho mình ngày sinh dương lịch để tra cứu.")
        if personal_feng and any(len(ids) > 1 for ids in seeds.values()):
            reasons.append("Bạn muốn tra theo mệnh hoặc thông tin ngày sinh nào?")
        if personal_feng and analysis["birthYear"] and not analysis["birthDate"] and not any(seeds.values()):
            reasons.append("Bạn cho mình ngày sinh dương lịch để xác định đúng năm âm lịch quanh dịp Tết nhé.")
        if reasons:
            sources["fengShui"] = "needs_clarification"
            if "product" in intents:
                sources["product"] = "needs_clarification"
            analysis["needsClarification"] = True
            context["status"] = "needs_clarification"
            return context
        if personal_feng and not analysis["birthYear"] and structured:
            subject = next(r for r in analysis["entities"] if r.get("type") in seeds)
            context["fengSubject"] = ("mệnh " if subject["type"] == "Element" else "") + subject["name"]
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

    evidence_query = context.get("resolvedQuestion", question)
    knowledge_hits, statuses = knowledge(evidence_query, analysis, release, exact, structured)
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
        elif personal_feng and not palette:
            sources["product"] = "missing_verified_palette"
        elif catalog is None:
            sources["product"] = "unavailable"
        else:
            products, kg_status = search_products(catalog, analysis, palette)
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
