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

from .catalog_retrieval import catalog_palette, mapped_evidence, outside_target_band, search_products
from .conversation import (CONDITIONAL_PRICE, PENDING_REPLY, POLICY_TOPIC, RELAX_OCCASION, apply_turn, birth_parts,
                           fill_birth, intent_context, live_target)
from .embedding import EmbeddingReleaseError, get_encoder
from .embedding_text import policy_sections
from .intent_llm import IntentUnavailable, classify
from .knowledge_retrieval import (LexicalIndex, domain_lexical, evidence_row, feng_shui, fuse,
                                  related_claims)
from .llm_provider import ProviderError
from .query_analysis import GREETING, analyze_question, fold, resolve, words, phrase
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
    turn = dict(conversation.get("turn", {}))
    reference = question
    if re.search(r"\b(loai nay|mau nay|loai do|mau do|san pham nay)\b", fold(question)):
        subject = conversation.get("subject")
        if isinstance(subject, str) and 0 < len(subject) <= 180:
            reference += "\nĐối tượng đang trao đổi: " + subject
    context = {"question": question, "status": "no_evidence", "sources": {}}
    pending = state.get("pending") or {}
    if not pending and state.get("history") and state["history"][-1].get("status") == "needs_clarification":
        previous = state["history"][-1]
        pending = {"question": previous.get("question"), "intents": previous.get("intents", [])}
    active_intents = pending.get("intents") or state.get("intents") or []
    if turn.get("resumePending") or turn.get("clarify"):
        return context | {"demand": pending.get("question") or state.get("purpose") or question,
                          "continuation": True, "status": "needs_clarification",
                          "analysis": {"intents": active_intents, "clarificationReasons":
                                       [turn["clarify"]] if turn.get("clarify") else pending["reasons"]},
                          "missingSlots": (["comparisonTargets"] if "comparisonTargets" in turn else ["reference"])
                          if turn.get("clarify") else pending.get("missingSlots", [])}
    q = fold(question)
    relax_occasion = RELAX_OCCASION.search(q)
    conditional_occasion = bool(relax_occasion and relax_occasion.group().startswith("neu"))
    relax_price = CONDITIONAL_PRICE.search(q)
    prefer_palette = re.search(r"\b(?:uu tien|chi can|mien la|cu goi y|cu tim|chon mau|dung mau|doi sang|thay bang)\b"
                               r"[^.!?]*?\bhop (?:voi )?menh\b", q)
    choosing_color = "colorPriority" in pending.get("missingSlots", [])
    prefer_palette = prefer_palette or (choosing_color and words(question) in {"mau hop menh", "hop menh"})
    keep_color = choosing_color and re.search(r"\bgiu\s+mau\b", q)
    feng_active = "feng_shui" in active_intents and not (turn.get("reset") or re.search(POLICY_TOPIC, q))
    personal_request = bool(re.search(r"\b(?:menh|nap am|can chi|phong thuy|nam sinh|ngay sinh)\b", q))
    supplied_birth = birth_parts(question, allow_bare_year=bool(feng_active and pending)) if (
        personal_request or feng_active and (len(q.split()) <= 9 or re.search(r"\bsinh\b", q))) else {}
    explicit_element = re.fullmatch(r"(?:toi |minh )?(?:thuoc )?(?:menh )?(kim|moc|thuy|hoa|tho)[.!?]*", q)
    direct_birth = bool(feng_active and supplied_birth and re.fullmatch(
        r"(?:(?:toi|minh|sinh|ngay|thang|nam|duong lich|am lich)\b|[\d\s/.,!?-])+", q))
    analysis_mode = "rule" if feng_active and (explicit_element or direct_birth) else mode
    release = current_release()
    kg = release[0]
    proposal = None
    if analysis_mode != "rule":
        try:
            proposal = classify(question, intent_context({} if turn.get("reset") else state))
        except IntentUnavailable as exc:
            proposal = exc
        except ProviderError as exc:
            if exc.reason not in {"invalid_output", "provider_unavailable", "timeout", "rate_limited", "provider_busy"}:
                raise
            if mode == "llm" and exc.reason != "invalid_output":
                raise
            rule = analyze_question(question, kg, mode="rule", followup=turn)
            if (not rule["intents"] or "policy" in rule["intents"] and
                    (rule["intents"] != ["policy"] or rule["needsClarification"] or len(rule["policyCodes"]) != 1)):
                raise
            proposal = IntentUnavailable(exc.reason)

    def classify_once(_):
        if isinstance(proposal, IntentUnavailable):
            raise proposal
        return proposal

    has_proposal = isinstance(proposal, dict)
    model_continuation = has_proposal and proposal["continuation"] and proposal["action"] != "new_task"
    continuation = bool(not turn.get("reset") and (turn or model_continuation and active_intents))
    if re.search(POLICY_TOPIC, q) and active_intents and "policy" not in active_intents:
        continuation = False
    if feng_active and explicit_element:
        reference = "mệnh " + explicit_element[1]
        if pending.get("question"):
            reference = pending["question"] + "\n" + reference
        context["birthSlots"] = {}
        turn["intents"] = active_intents
        if state.get("search"):
            turn["inherit"] = state["search"]
        continuation = True
    elif supplied_birth or (feng_active and (turn.get("fengReference") or turn.get("inherit") or continuation and pending)):
        inherits_birth = feng_active and (direct_birth or continuation)
        previous_birth = state.get("birth", {}) if inherits_birth else {}
        if supplied_birth or previous_birth:
            slots, missing, clarification = fill_birth(previous_birth, supplied_birth)
            context["birthSlots"] = slots
            if supplied_birth and re.search(r"\b(?:am lich|lich am)\b", q):
                context["birthSlots"] = previous_birth
                missing = ["birthDay", "birthMonth", "birthYear"]
                clarification = "Bạn cho mình ngày sinh dương lịch để đối chiếu với lịch âm nhé."
            if inherits_birth:
                turn["intents"] = list(active_intents)
                if state.get("search"):
                    turn["inherit"] = state["search"]
                continuation = True
                if direct_birth and pending.get("question"):
                    reference = pending["question"]
            year_only = set(slots) == {"birthYear"} and missing == ["birthDay", "birthMonth"] and not re.search(
                r"\b(?:am lich|lich am)\b", q)
            if clarification and not year_only:
                intents = sorted(set(turn.get("intents", ())) | (set(proposal["intents"]) if has_proposal else set())
                                 | {"feng_shui"})
                return context | {"demand": reference if not continuation or not pending else pending["question"],
                                  "continuation": continuation, "newTopic": bool(state.get("purpose") and not continuation),
                                  "missingSlots": missing,
                                  "status": "needs_clarification",
                                  "analysis": {"intents": intents, "clarificationReasons": [clarification]}}
            turn["birthSlots"] = slots
            if slots.get("birthDate") and (inherits_birth or not supplied_birth):
                reference += "\nSinh ngày " + slots["birthDate"]
            elif year_only and (inherits_birth or not re.search(r"\bnam\s+\d{4}\b", q)):
                reference += f"\nSinh năm {slots['birthYear']}"
    if feng_active and (turn.get("inherit") or turn.get("fengReference")):
        turn["intents"] = sorted(set(turn.get("intents", ())) | set(active_intents))
        if not context.get("birthSlots") and state.get("fengSubject") and not explicit_element:
            reference += "\n" + state["fengSubject"]
    if pending.get("question") and not turn.get("reset") and not turn.get("intents"):
        if continuation or PENDING_REPLY.fullmatch(q):
            reference = pending["question"] + "\n" + question
            continuation = True
            # The model sees the latest reply, but routing must retain the pending task.
            if has_proposal:
                inherited = set(pending.get("intents", ())) | set(proposal["intents"])
                proposal = {**proposal, "intents": sorted(inherited - {"greeting", "out_of_scope"}) or proposal["intents"],
                            "needsClarification": False}
    if continuation and not turn and not pending and state.get("search") and "product" in proposal["intents"]:
        turn["inherit"] = state["search"]
    palette_choice = prefer_palette and state.get("fengSubject")
    if (relax_occasion or relax_price or palette_choice or (choosing_color and (prefer_palette or keep_color))) and state.get("search") and not turn.get("reset"):
        turn["inherit"] = state["search"]
        turn["intents"] = active_intents
        if choosing_color and state.get("fengSubject"):
            reference += "\n" + state["fengSubject"]
        continuation = True
    if model_continuation and not turn.get("reset") and state.get("search") and proposal["action"] in {
            "add_information", "replace_slot", "remove_slot", "relax_slot", "answer_clarification"}:
        turn.setdefault("inherit", state["search"])
        if proposal["action"] == "remove_slot" and not (relax_price or relax_occasion):
            turn["removeFields"] = sorted(set(turn.get("removeFields", ())) | set(proposal.get("updateFields", ())))
        continuation = True
    if relax_price:
        context["relaxPrice"] = True
        turn.setdefault("intents", ["product"])
    if turn.get("inherit") and not turn.get("intents"):
        turn["intents"] = [i for i in active_intents if i in ("product", "selection", "style")]
    extends_task = turn.get("fengReference") and "product" not in active_intents and (
        has_proposal and "product" in proposal["intents"] or re.search(r"\b(?:tim|mua|chon|goi y)\b", q))
    demand = (state.get("purpose") or pending.get("question") or question) if continuation and not extends_task else question
    context.update(demand=demand,
                   continuation=continuation, newTopic=bool(state.get("purpose") and not continuation))
    if reference != question:
        context["resolvedQuestion"] = reference
    elif continuation and has_proposal and proposal["resolvedQuestion"]:
        context["resolvedQuestion"] = proposal["resolvedQuestion"]
    preliminary = analyze_question(reference, kg, mode=analysis_mode, classifier=classify_once, followup=turn)
    if pending.get("reasons") and not turn.get("reset") and not preliminary["intents"]:
        return context | {"demand": pending["question"], "missingSlots": pending.get("missingSlots", []),
                          "status": "needs_clarification",
                          "analysis": {"intents": pending["intents"], "clarificationReasons": pending["reasons"]}}
    if "product" not in preliminary["intents"] and not turn.get("target") and not turn.get("targets"):
        return route(context, reference, preliminary, release)
    catalog = None
    try:
        catalog = catalog_snapshot()
        if turn and turn.get("purpose") == "care":
            pair = live_target(catalog, turn["target"])
            if pair is not None:
                reference = reference + "\nĐối tượng đang trao đổi: " + pair[0]["name"]
                context["resolvedQuestion"] = reference
        removed = set(turn.get("removeFields", ())) | {turn.get("remove")}
        if relax_occasion and not conditional_occasion:
            removed.add("OCCASION")
            turn["removeFields"] = sorted(removed - {None})
        literal_entities = resolve(question, kg, catalog)
        explicit_colors = {row["id"] for row in literal_entities if row.get("type") == "COLOR"
                           and row["kind"] == "attribute" and not row["negative"]}
        explicit_feng = any(row.get("type") in {"Element", "NapAm", "CanChi"} for row in literal_entities)
        replaces_palette = (bool(removed & {"COLOR", "fengColor", "feng_shui"}) or
                            (explicit_colors and not explicit_feng and not prefer_palette))
        old_search = turn.get("inherit") or {}
        saved_feng = old_search.get("fengColor", "feng_shui" in active_intents)
        if (old_search and (saved_feng or palette_choice) and state.get("fengSubject")
                and not (explicit_feng or replaces_palette)):
            reference += "\n" + state["fengSubject"]
            turn["intents"] = sorted(set(turn.get("intents", ())) | {"feng_shui"})
        analysis = analyze_question(reference, kg, catalog, mode=analysis_mode,
                                    classifier=classify_once, followup=turn)
        if turn and "clarificationReasons" in analysis:
            apply_turn(catalog, analysis, turn)
        if conditional_occasion:
            context["conditionalOccasion"] = [row for row in analysis["softPreferences"]
                                              if row.get("type") == "OCCASION" and row["kind"] == "attribute"]
        elif relax_occasion:
            for field in ("productFilters", "softPreferences"):
                analysis[field] = [row for row in analysis[field] if row.get("type") != "OCCASION"]
        if turn.get("inherit"):
            inherited_colors = {row["id"] for row in turn["inherit"].get("filters", [])
                                if row.get("type") == "COLOR"} - explicit_colors
            context["inheritedColors"] = sorted(inherited_colors)
            context["preferPalette"] = bool(prefer_palette)
            context["keepColor"] = bool(keep_color)
        if replaces_palette or (old_search.get("fengColor") is False and not explicit_feng and not prefer_palette
                                and not re.search(r"\bhop (?:voi )?menh\b", q)):
            analysis["intents"] = [intent for intent in analysis["intents"] if intent != "feng_shui"]
            context["fengColor"] = False
        if "feng_shui" in removed:
            context["removeFengSubject"] = True
        recipient = proposal.get("recipient", "") if has_proposal else ""
        context["recipient"] = (None if "recipient" in removed else
                                recipient if recipient and phrase(words(question), words(recipient)) else
                                state.get("recipient") if continuation else None)
        return route(context, reference, analysis, release, catalog)
    except (BusinessDataError, OSError):
        if catalog is None:
            context["sources"]["catalog"] = "unavailable"
        if "product" in preliminary["intents"]:
            context["sources"]["product"] = "unavailable"
            context["productLookupFailed"] = True
            context.pop("productNote", None)
            return context | {"status": "no_evidence", "analysis": preliminary}
        analysis = analyze_question(reference, kg, mode=analysis_mode, classifier=classify_once, followup=turn)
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
                    if calendar and calendar.get("assumption"):
                        context["missingSlots"] = ["birthDay", "birthMonth"]
                        reasons.append("Bạn sinh ngày và tháng nào theo dương lịch để mình đối chiếu đúng mốc Tết?")
                    else:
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
        palette_codes = catalog_palette(catalog, palette, kg.version) if catalog is not None and palette else set()
        if palette_codes and context.get("inheritedColors"):
            conflicting = [row for row in analysis["productFilters"]
                           if row["id"] in context["inheritedColors"] and row.get("type") == "COLOR"
                           and ("COLOR", row["code"]) not in palette_codes]
            if conflicting and context["preferPalette"]:
                analysis["productFilters"] = [row for row in analysis["productFilters"] if row not in conflicting]
            elif conflicting and context["keepColor"]:
                palette = []
                personal_feng = False
            elif conflicting and not reasons:
                context["missingSlots"] = ["colorPriority"]
                reasons.append("Bạn muốn giữ màu đã chọn hay ưu tiên màu hợp mệnh?")
        if reasons:
            sources["product"] = "needs_clarification"
        elif personal_feng and not palette_codes:
            sources["product"] = "missing_verified_palette"
            context["productNote"] = "Mình chưa xác minh được màu hợp mệnh trong danh mục sản phẩm."
        elif catalog is None:
            sources["product"] = "unavailable"
        else:
            criteria = analysis
            ceiling = analysis["price"].get("max")
            if context.get("relaxPrice") and ceiling is not None and analysis["availability"] is None:
                criteria = analysis | {"availability": "in_stock"}
            products, kg_status = search_products(catalog, criteria, palette)
            occasions = context.get("conditionalOccasion")
            if occasions:
                eligible, _ = search_products(
                    catalog, criteria | {"productFilters": [*criteria["productFilters"], *occasions]}, palette, limit=1
                )
                if not eligible:
                    analysis["softPreferences"] = [row for row in analysis["softPreferences"]
                                                   if row.get("type") != "OCCASION"]
                    products, kg_status = search_products(
                        catalog, criteria | {"softPreferences": analysis["softPreferences"]}, palette
                    )
            if not products and context.get("relaxPrice") and ceiling is not None:
                higher_price = {key: value for key, value in analysis["price"].items()
                                if key not in {"max", "maxOperator"}}
                if higher_price.get("min", 0) <= ceiling:
                    higher_price.update(min=ceiling, minOperator=">")
                products, kg_status = search_products(catalog, criteria | {"price": higher_price}, palette)
                if products:
                    context["productNote"] = (
                        f"Chưa tìm thấy món trong mức giá ban đầu. Các gợi ý dưới đây trên {money_label(ceiling)} "
                        "theo lựa chọn của bạn."
                    )
            target = analysis["price"].get("target")
            if products and target is not None:
                nearest = min(products, key=lambda row: abs(row["price"] - target))
                difference = nearest["price"] - target
                if outside_target_band(nearest["price"], target):
                    direction = "cao hơn" if difference > 0 else "thấp hơn"
                    note = (f"Chưa có gợi ý trong vùng ưu tiên quanh {money_label(target)}. "
                            f"Món gần nhất {direction} {money_label(abs(difference))}.")
                    context["productNote"] = " ".join(filter(None, (context.get("productNote"), note)))
            if not products:
                labels = [row["name"] for row in analysis["productFilters"] if row.get("name")]
                labels += list(analysis["hardConstraints"]["productFamily"][:1])
                labels += [f"{analysis['price'].get(key + 'Operator', operator)} {money_label(analysis['price'][key])}"
                           for key, operator in (("min", ">="), ("max", "<=")) if key in analysis["price"]]
                if palette:
                    labels.append("màu hợp mệnh")
                if labels:
                    context["productNote"] = "Điều kiện đang áp dụng: " + ", ".join(labels) + "."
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


def money_label(amount):
    return f"{amount:,}".replace(",", ".") + " ₫"
