"""Turn planning with caller-owned, JSON-serializable conversation state."""

from copy import deepcopy
from datetime import date
import re

from pipelines.commerce import lookup_variants

from .privacy import redact
from .query_analysis import LIMIT, MONEY, ROUTES, birth, fold, words

REFERENCE = re.compile(r"\b(?:cai|chiec|mau|mon|san pham|loai|bien the)(?:\s+(?:thu\s+)?"
                       r"(dau tien|nhat|mot|hai|ba|tu|bon|nam|[1-9])|\s+(do|nay|kia|vua roi))\b")
ORDINALS = {"dau tien": 1, "nhat": 1, "mot": 1, "hai": 2, "ba": 3, "tu": 4, "bon": 4, "nam": 5}
COMPARE = re.compile(r"\b(?:so sanh|khac nhau|khac gi)\b")
NUMBERED = re.compile(r"\bthu (nhat|mot|hai|ba|tu|bon|nam|[1-9])\b")
FOLLOW = re.compile(r"^(?:the|vay|con|doi sang|chuyen sang|thay bang|tang|giam|bo|khong can)\b|"
                    r"\b(?:re hon|dat hon|phu hop hon|ngan sach|muc gia|them lua chon)\b")
CONDITIONAL_PRICE = re.compile(
    r"\bneu\b[^.!?]*?\b(?:khong co|khong tim thay)\b[^.!?]*?\bthi\b[^.!?]*?\bdat hon\b")
RELAX_OCCASION = re.compile(r"\b(?:neu khong co|khong can|bo dieu kien)\b[^.!?]*?\bdip\b")
REMOVE_FENG_COLOR = re.compile(
    r"\b(?:bo|khong can|khong nhat thiet)\s+(?:dieu kien\s+)?mau\s+(?:sac\s+)?(?:hop (?:voi )?menh|phong thuy)\b")
ATTRIBUTE_FIELDS = {"mau": "COLOR", "mau sac": "COLOR", "men": "GLAZE", "loai men": "GLAZE",
                    "chat lieu": "MATERIAL", "loai gom": "CERAMIC_TYPE", "phong cach": "STYLE",
                    "hinh dang": "SHAPE", "be mat": "FINISH", "khong gian": "SPACE",
                    "cong dung": "USAGE", "ky thuat": "TECHNIQUE", "dip tang": "OCCASION"}
SEARCH_FIELDS = {**ATTRIBUTE_FIELDS, "gia": "price", "muc gia": "price", "ngan sach": "price",
                 "dip": "OCCASION", "loai": "family", "loai san pham": "family",
                 "nguoi nhan": "recipient", "phong thuy": "feng_shui", "menh": "feng_shui",
                 "ton kho": "availability", "so luong": "quantity"}
POLICY_TOPIC = r"\b(chinh sach|hoan tien|doi tra|tra hang|thanh toan|giao hang|huy don)\b"
CARE_TOPIC = rf"(?:{ROUTES['care']})|\b(?:chau rua|lau)\b"
FENG_TOPIC = r"\b(?:menh|tuoi|nap am|can chi|ngu hanh)\s+(?:do|nay|vua roi)\b"
REMOVE = re.compile(r"^(?:bo|khong can)\s+(?:yeu cau\s+|dieu kien\s+)?(.+?)(?:\s+nua)?[.!?]*$")
PENDING_REPLY = re.compile(r"^(?:toi |minh )?(?:muon |can )?(?:hoi ve |tim )?(?:do )?gom(?: su)?[.!?]*$")
SLOT_UPDATE = re.compile(rf"^(?:khoang\s+)?{MONEY}[.!?]*$|"
                         r"\b(?:phong cach|mau sac|chat lieu|loai men|loai mau|loai tru|ngoai tru|khong lay)\b|"
                         r"^(?:(?:(?:toi|minh)\s+)?(?:thich|uu tien|muon|chon)\s+)?(?:mau|men|con hang|het hang)\b")
BIRTH_FIELDS = {"birthDay": "ngày", "birthMonth": "tháng", "birthYear": "năm"}
TASK_KEYS = ("search", "focus", "displayed", "birth", "purpose", "pending", "intents", "taskStatus", "fengSubject", "recipient")
RESUME = re.compile(r"^(?:hay )?(?:quay lai|tiep tuc)\s+(?:nhu cau|yeu cau|viec|chu de)\s+(?:truoc|cu|luc nay|vua roi)[.!?]*$")


def birth_parts(question, *, allow_bare_year=False):
    q = fold(question).strip(" .!?")
    try:
        _, full = birth(q, True)
    except ValueError:
        full = None
    if full:
        value = date.fromisoformat(full)
        return dict(zip(BIRTH_FIELDS, (value.day, value.month, value.year)))
    parts = {}
    iso = re.search(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", q)
    if iso:
        year, month, day = map(int, iso.groups())
        return dict(zip(BIRTH_FIELDS, (day, month, year)))
    for key, label in zip(BIRTH_FIELDS, ("ngay", "thang", "nam")):
        digits = r"\d{4}" if key == "birthYear" else r"\d{1,2}"
        match = re.search(rf"\b{label}\s+({digits})\b", q)
        if match:
            parts[key] = int(match[1])
    numeric = re.fullmatch(r"(?:(?:sinh\s+)?ngay\s+)?(\d{1,2})[/-](\d{1,2})(?:[/-](\d{4}))?", q)
    if numeric:
        parts.update({key: int(value) for key, value in zip(BIRTH_FIELDS, numeric.groups()) if value})
    if re.fullmatch(r"(?:toi |minh )?sinh\s+(\d{4})", q):
        parts["birthYear"] = int(q[-4:])
    if allow_bare_year and re.fullmatch(r"\d{4}", q):
        parts["birthYear"] = int(q)
    return parts


def fill_birth(previous, supplied):
    current = {key: previous[key] for key in BIRTH_FIELDS if previous.get(key) is not None}
    if previous.get("birthDate"):
        old = date.fromisoformat(previous["birthDate"])
        current.update(zip(BIRTH_FIELDS, (old.day, old.month, old.year)))
    updated = current | supplied
    invalid = [key for key, value in updated.items() if not (
        1 <= value <= {"birthDay": 31, "birthMonth": 12, "birthYear": 9999}[key])]
    if not invalid and "birthDay" in updated and "birthMonth" in updated:
        try:
            checked = date(updated.get("birthYear", 2000), updated["birthMonth"], updated["birthDay"])
        except ValueError:
            invalid = ["birthDay", "birthMonth"]
        else:
            if "birthYear" in updated:
                updated["birthDate"] = checked.isoformat()
    if invalid:
        known = {key: value for key, value in updated.items() if key not in invalid}
        return known, invalid, "Ngày sinh chưa hợp lệ. Bạn kiểm tra lại " + " và ".join(BIRTH_FIELDS[k] for k in invalid) + " sinh nhé."
    missing = [key for key in BIRTH_FIELDS if key not in updated]
    question = "Bạn sinh " + " và ".join(BIRTH_FIELDS[key] + " nào" for key in missing) + "?"
    return updated, missing, question if missing else None


def intent_context(state):
    pending = state.get("pending") or {}
    search = state.get("search") or {}
    history = [{"question": redact(row.get("question", ""))[:260],
                "answer": redact(row.get("answer", ""))[:220]}
               for row in (state.get("history") or [])[-3:] if isinstance(row, dict)]
    return {
        "recentTurns": history,
        "purpose": state.get("purpose"),
        "intents": state.get("intents", []),
        "fengSubject": state.get("fengSubject"),
        "recipient": state.get("recipient"),
        "knownBirthSlots": list(state.get("birth", {})) if isinstance(state.get("birth"), dict) else [],
        "pending": {"question": pending.get("question"), "reasons": pending.get("reasons"),
                    "intents": pending.get("intents"), "missingSlots": pending.get("missingSlots", [])},
        "search": {**{key: search.get(key) for key in ("family", "price", "availability", "quantity", "fengColor")},
                   **{key: [{"type": row.get("type"), "name": row.get("name")} for row in search.get(key, [])]
                      for key in ("filters", "preferences", "excluded")}},
        "displayed": [{"position": i, "name": row.get("name"), "variant": row.get("variant")}
                      for i, row in enumerate(state.get("displayed", [])[:5], 1)],
        "focus": (state.get("focus") or {}).get("name"),
    }


def prior_state(conversation):
    if conversation is None:
        return {}
    if not isinstance(conversation, dict):
        raise ValueError("conversation must be an independent state mapping")
    return deepcopy(conversation)


def plan_turn(question, state):
    q = fold(question)
    reset = re.search(r"\b(?:bat dau lai|tim lai tu dau|yeu cau moi|bo tat ca dieu kien)\b", q)
    if reset:
        return question[reset.end():].strip(" ,.;:") or "Tìm sản phẩm", {"reset": True}
    search = state.get("search") if isinstance(state.get("search"), dict) else {}
    if search and REMOVE_FENG_COLOR.search(q):
        return question, {"inherit": search, "removeFields": ["fengColor"]}
    changed = re.search(r"\bkhong can .+?\bnua\s*[,;]?\s*(?:hay\s+)?(?=tim|mua|chon)", q)
    if changed:
        return question[changed.end():].strip(), {"reset": True}
    pending_slots = (state.get("pending") or {}).get("missingSlots", [])
    short_price = re.fullmatch(rf"(?:(?:tam|khoang|xap xi)\s+)?{MONEY}(?:\s+vnd)?[.!?]*", q.strip())
    if short_price and "price" in pending_slots:
        return question, {"inherit": search or {"price": {}}, "intents": ["product"]}
    shown = state.get("displayed") if isinstance(state.get("displayed"), list) else []
    focus = state.get("focus") if isinstance(state.get("focus"), dict) else None
    waiting_compare = (state.get("pending") or {}).get("comparisonTargets")
    ordinals = NUMBERED.findall(q)
    if (COMPARE.search(q) or waiting_compare is not None) and ordinals:
        targets = list(waiting_compare or [])
        for ordinal in ordinals:
            number = ORDINALS.get(ordinal) or int(ordinal)
            if number <= len(shown) and shown[number - 1] not in targets:
                targets.append(shown[number - 1])
        if len(targets) < 2:
            return question, {"clarify": "Bạn muốn chọn thêm biến thể nào để so sánh?",
                              "comparisonTargets": targets}
        return question, {"targets": targets, "purpose": "product"}
    if COMPARE.search(q) and re.search(
            r"\b(?:hai|2|ca hai|cac)\s*(?:loai|mau|bien the|san pham)\s+(?:nay|do|vua roi)\b", q):
        if len(shown) != 2:
            return question, {"clarify": "Bạn muốn so sánh hai biến thể nào trong danh sách?"}
        return question, {"targets": shown, "purpose": "product"}
    reference_text = words(question)
    original_tokens = words(question, accents=True).split()
    reference = next((match for match in REFERENCE.finditer(reference_text)
                      if match[2] != "do" or original_tokens[
                          reference_text[:match.end()].count(" ")] in {"đó", "do"}), None)
    if reference:
        ordinal, _ = reference.groups()
        if ordinal:
            number = ORDINALS[ordinal] if ordinal in ORDINALS else int(ordinal)
            selected = shown[number - 1] if number <= len(shown) else None
        else:
            selected = focus or (shown[0] if len(shown) == 1 else None)
        if not selected:
            return question, {"clarify": "Bạn đang nói tới sản phẩm hoặc biến thể nào trong danh sách?"}
        purpose = "care" if re.search(CARE_TOPIC, q) else "product"
        return question, {"target": selected, "purpose": purpose}
    if re.match(r"^(?:the|vay|con)\b", q) and re.search(CARE_TOPIC, q) and focus:
        return question, {"target": focus, "purpose": "care"}
    if re.search(POLICY_TOPIC, q):
        return question, {}
    if re.search(r"\b(?:la gi|dinh nghia|giai thich khai niem)\b", q):
        return question, {}

    if re.search(FENG_TOPIC, q) and (state.get("birth") or state.get("fengSubject")):
        return question, {"fengReference": True}
    if search and re.match(r"^(?:(?:toi|minh) muon\s+|cho minh\s+)?(?:tim|mua)\b", q) and not re.search(
            r"\b(re hon|dat hon)\b", q):
        return question, {"reset": True}
    if search:
        if CONDITIONAL_PRICE.search(q):
            return question, {"inherit": search}
        if RELAX_OCCASION.search(q):
            return question, {"inherit": search}
        unrestricted = {field for label, field in SEARCH_FIELDS.items() if re.search(
            rf"\b{re.escape(label)}\s+(?:nao|bao nhieu|gi)\s+cung duoc\b", q)}
        if unrestricted:
            return question, {"inherit": search, "removeFields": sorted(unrestricted)}
        if re.search(MONEY, q) and (short_price
                                     or re.match(r"^(?:(?:toi|minh)\s+)?(?:nang|tang|giam|ha|doi)\b", q)):
            return question, {"inherit": search}
    if not search or not (FOLLOW.search(q) or SLOT_UPDATE.search(q)
                          or re.match(rf"^(?:duoi|tren|toi da|khong qua)\s+{MONEY}", q)):
        return question, {}
    if re.search(CARE_TOPIC, q) and not re.search(r"\b(tim|mua|con hang|re hon|gia)\b", q):
        return question, {}
    removal = REMOVE.fullmatch(q)
    if removal:
        term = words(removal[1])
        if term in ("ngan sach", "muc gia", "gia"):
            return question, {"inherit": search, "remove": "price"}
        if term in ("ton kho", "con hang", "het hang"):
            return question, {"inherit": search, "remove": "availability"}
        field = SEARCH_FIELDS.get(term)
        if field is None:
            matches = {r["type"] for r in search.get("filters", [])
                       if r.get("kind") == "attribute" and words(r.get("name", "")) == term}
            field = next(iter(matches)) if len(matches) == 1 else None
        if field:
            return question, {"inherit": search, "remove": field}
        return question, {"clarify": "Bạn muốn bỏ điều kiện nào khỏi bộ lọc đang dùng?"}
    relative = re.search(r"\b(re hon|dat hon)\b", q)
    if relative:
        anchor = focus or (shown[0] if len(shown) == 1 else None)
        if not anchor:
            return question, {"clarify": "Bạn muốn so giá với sản phẩm hoặc mức giá nào?"}
        return question, {"inherit": search, "anchor": anchor, "relative": relative[1]}
    return question, {"inherit": search}


def live_target(catalog, target):
    if not isinstance(target, dict):
        return None
    pid, vid = target.get("productId"), target.get("variantId")
    product = next((p for p in catalog["products"] if p["id"] == pid and p["isActive"]), None)
    variant = next((v for v in catalog["variants"] if v["id"] == vid and v["productId"] == pid), None)
    return (product, variant) if product and variant else None


def apply_turn(catalog, analysis, plan):
    targets = plan.get("targets") or ([plan["target"]] if plan.get("target") else [])
    if targets:
        pairs = [live_target(catalog, target) for target in targets]
        if not all(pairs):
            analysis["clarificationReasons"].append("Biến thể đã chọn không còn khả dụng trong catalog.")
            return
        if "product" in analysis["intents"]:
            analysis["productFilters"] = [{"kind": "variant", "id": variant["id"], "name": variant["variantName"]}
                                          for _, variant in pairs] + [
                                              row for row in analysis["productFilters"] if row["kind"] == "attribute"
                                          ]
            analysis["targetOrder"] = [variant["id"] for _, variant in pairs]
            analysis["hardConstraints"]["productFamily"] = ()
            analysis["compare"] = len(pairs) > 1
        return

    inherited = plan.get("inherit")
    if not inherited:
        return
    current = analysis["productFilters"]
    family = analysis["hardConstraints"]["productFamily"]
    prior_family = tuple(inherited.get("family", ()))
    id_kinds = {"category", "product", "variant"}
    replace_kind = bool(family or any(r["kind"] in id_kinds for r in current))
    removed = set(plan.get("removeFields", ()))
    if plan.get("remove"):
        removed.add(plan["remove"])
    analysis["giftAdvice"] |= inherited.get("giftAdvice", False)
    if analysis["giftAdvice"]:
        analysis["softPreferences"] += [row for row in current if row.get("type") == "OCCASION"]
        current = [row for row in current if row.get("type") != "OCCASION"]
    current_exclusions = analysis.get("excluded", [])
    exclusions = {(r["type"], r["code"]): r for r in current_exclusions}
    wanted = {(r["type"], r["code"]) for r in current if r["kind"] == "attribute"}
    for row in inherited.get("excluded", []):
        key = (row["type"], row["code"])
        if key not in wanted and row["type"] not in removed:
            exclusions.setdefault(key, row)
    analysis["excluded"] = [r for r in exclusions.values() if r["type"] not in removed]
    present_types = {r["type"] for r in (*current, *analysis["softPreferences"], *current_exclusions)
                     if r["kind"] == "attribute"}
    active_ids = {row["id"] for key in ("categories", "products", "variants", "values") for row in catalog[key]
                  if row.get("isActive", True)}
    previous = [r for r in inherited.get("filters", [])
                if r["id"] in active_ids and (not (replace_kind or "family" in removed) or r["kind"] not in id_kinds)
                and r.get("type") not in present_types | removed
                and (r.get("type"), r.get("code")) not in exclusions]
    unavailable = [r for r in inherited.get("filters", []) if r["id"] not in active_ids
                   and r.get("type") not in present_types | removed
                   and not (r["kind"] in id_kinds and (replace_kind or "family" in removed))]
    if unavailable:
        analysis["clarificationReasons"].append("Một điều kiện đã lưu không còn trong catalog. Bạn muốn thay bằng gì?")
    analysis["productFilters"] = [r for r in (*current, *previous) if r.get("type") not in removed]
    analysis["softPreferences"] = [r for r in analysis["softPreferences"] if r.get("type") not in removed]
    replaced = present_types | removed
    analysis["softPreferences"] += [r for r in inherited.get("preferences", [])
                                    if r.get("type") not in replaced and r.get("id") in active_ids]
    if "price" in removed:
        analysis["price"] = {}
    elif not analysis["price"]:
        analysis["price"] = inherited.get("price", {}).copy()
    if "availability" in removed:
        analysis["availability"] = None
    else:
        analysis["availability"] = analysis["availability"] or inherited.get("availability")
    analysis["quantity"] = None if "quantity" in removed else analysis["quantity"] or inherited.get("quantity")
    if plan.get("anchor"):
        reference = live_target(catalog, plan["anchor"])
        price = None
        if reference:
            variant = lookup_variants([reference[1]["id"]]).get(reference[1]["id"])
            if variant and variant["productId"] == reference[0]["id"] and variant["product"]["isActive"]:
                price = variant
        if price is None:
            analysis["clarificationReasons"].append("Biến thể dùng để so giá không còn khả dụng. Bạn muốn dùng mức giá nào?")
        else:
            value = price["price"]
            if plan["relative"] == "re hon":
                existing = analysis["price"].get("max", LIMIT)
                if value <= existing:
                    analysis["price"].update(max=value, maxOperator="<")
            else:
                existing = analysis["price"].get("min", 0)
                if value >= existing:
                    analysis["price"].update(min=value, minOperator=">")
            analysis["productFilters"] = [r for r in analysis["productFilters"] if r["kind"] not in ("variant", "product")]
    if "family" in removed or (replace_kind and not family):
        prior_family = ()
    analysis["hardConstraints"] = {"productFamily": family or prior_family, "price": analysis["price"],
                                   "availability": analysis["availability"], "quantity": analysis["quantity"]}


def next_state(state, question, context, response, history_limit, plan):
    result = dict(state)
    if plan.get("reset") or context.get("newTopic"):
        if state.get("purpose"):
            result["previousTask"] = {key: state[key] for key in TASK_KEYS if key in state}
        for key in TASK_KEYS:
            result.pop(key, None)
    analysis = context.get("analysis", {})
    demand = redact(context.get("demand", question))[:600]
    if response["status"] == "needs_clarification":
        result["pending"] = {"question": demand, "reasons": response["clarification"],
                             "intents": analysis.get("intents", []),
                             "missingSlots": context.get("missingSlots", [])}
        if "comparisonTargets" in plan:
            result["pending"]["comparisonTargets"] = plan["comparisonTargets"]
    elif response["status"] not in ("greeting", "generation_unavailable"):
        result.pop("pending", None)
    if analysis.get("intents") and set(analysis["intents"]) - {"greeting", "out_of_scope"}:
        result["purpose"] = demand
        result["intents"] = analysis["intents"]
        result["taskStatus"] = "awaiting_information" if response["status"] == "needs_clarification" else "complete"
    preserve_search = bool(set(context.get("missingSlots", ())) & (BIRTH_FIELDS.keys() | {"colorPriority"}))
    if ("product" in analysis.get("intents", ()) and "productFilters" in analysis
            and (response["status"] != "needs_clarification" or preserve_search)
            and not (plan.get("target") or plan.get("targets"))):
        filters = [{k: row[k] for k in ("kind", "id", "name", "scope", "type", "code", "domainId") if k in row}
                   for row in analysis["productFilters"]]
        result["search"] = {"filters": filters, "preferences": analysis["softPreferences"],
                            "family": list(analysis["hardConstraints"]["productFamily"]),
                            "price": analysis["price"], "availability": analysis["availability"], "quantity": analysis["quantity"],
                            "giftAdvice": analysis.get("giftAdvice", False), "excluded": analysis.get("excluded", []),
                            "fengColor": context.get("fengColor", "feng_shui" in analysis["intents"])
                            and not context.get("keepColor")}
        result.pop("focus", None)
    if "birthSlots" in context:
        result["birth"] = context["birthSlots"]
        result.pop("fengSubject", None)
    elif analysis.get("birthYear") and not analysis.get("needsClarification"):
        result["birth"] = {field: analysis.get(field) for field in ("birthYear", "birthDate")}
    if context.get("fengSubject"):
        result["fengSubject"] = context["fengSubject"]
    if context.get("removeFengSubject"):
        result.pop("fengSubject", None)
        result.pop("birth", None)
    if "recipient" in context:
        if context["recipient"]:
            result["recipient"] = redact(context["recipient"])
        else:
            result.pop("recipient", None)
    if plan.get("target") and context.get("status") == "ok":
        result["focus"] = plan["target"]
    if "products" in context and not (plan.get("target") or plan.get("targets")):
        result["displayed"] = [{"productId": row["productId"], "variantId": row["variantId"],
                                "name": row["productName"], "variant": row["variantName"]}
                               for row in response["products"]]
        if len(result["displayed"]) == 1:
            result["focus"] = result["displayed"][0]
    history = state.get("history", [])
    entry = {"question": redact(question), "answer": response["answer"], "status": response["status"],
             "intents": analysis.get("intents", [])}
    result["history"] = [*history[-history_limit:], entry][-history_limit:] if history_limit else []
    result["generationModel"] = response["requestedModel"]
    return result
