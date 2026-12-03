"""Turn planning with caller-owned, JSON-serializable conversation state."""

from copy import deepcopy
import re

from .privacy import redact
from .query_analysis import LIMIT, fold, words

REFERENCE = re.compile(r"\b(?:cai|chiec|mau|mon|san pham|loai|bien the)(?:\s+(?:thu\s+)?"
                       r"(nhat|mot|hai|ba|tu|bon|nam|[1-9])|\s+(do|nay|kia|vua roi))\b")
ORDINALS = {"nhat": 1, "mot": 1, "hai": 2, "ba": 3, "tu": 4, "bon": 4, "nam": 5}
FOLLOW = re.compile(r"^(?:the|vay|con|doi sang|chuyen sang|thay bang|tang|giam|bo|khong can)\b|"
                    r"\b(?:re hon|dat hon|phu hop hon|ngan sach|muc gia|them lua chon)\b")
ATTRIBUTE_FIELDS = {"mau": "COLOR", "mau sac": "COLOR", "men": "GLAZE", "loai men": "GLAZE",
                    "chat lieu": "MATERIAL", "loai gom": "CERAMIC_TYPE", "phong cach": "STYLE",
                    "hinh dang": "SHAPE", "be mat": "FINISH", "khong gian": "SPACE",
                    "cong dung": "USAGE", "ky thuat": "TECHNIQUE", "dip tang": "OCCASION"}
POLICY_TOPIC = r"\b(chinh sach|hoan tien|doi tra|tra hang|thanh toan|giao hang|huy don)\b"
CARE_TOPIC = r"\b(bao quan|ve sinh|chau rua|lau|lo vi song|may rua bat|soc nhiet)\b"
FENG_TOPIC = r"\b(?:menh|tuoi|nap am|can chi|ngu hanh)\s+(?:do|nay|vua roi)\b"
REMOVE = re.compile(r"^(?:bo|khong can)\s+(?:yeu cau\s+|dieu kien\s+)?(.+?)(?:\s+nua)?[.!?]*$")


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
    changed = re.search(r"\bkhong can .+?\bnua\s*[,;]?\s*(?:hay\s+)?(?=tim|mua|chon)", q)
    if changed:
        return question[changed.end():].strip(), {"reset": True}
    search = state.get("search") if isinstance(state.get("search"), dict) else {}
    shown = state.get("displayed") if isinstance(state.get("displayed"), list) else []
    focus = state.get("focus") if isinstance(state.get("focus"), dict) else None
    if re.search(r"\b(?:so sanh|khac nhau|khac gi)\b", q) and re.search(
            r"\b(?:hai|2|ca hai|cac)\s*(?:loai|mau|bien the|san pham)\s+(?:nay|do|vua roi)\b", q):
        if len(shown) != 2:
            return question, {"clarify": "Bạn muốn so sánh hai biến thể nào trong danh sách?"}
        return question, {"targets": shown, "purpose": "product"}
    reference = REFERENCE.search(q)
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

    if re.search(FENG_TOPIC, q) and isinstance(state.get("birth"), dict):
        previous = state["birth"]
        if previous.get("birthDate"):
            return question + " Sinh ngày " + previous["birthDate"], {}
        if previous.get("birthYear"):
            return question + f" Sinh năm {previous['birthYear']}", {}
    if not search or not FOLLOW.search(q):
        return question, {}
    if re.match(r"^(?:toi muon\s+|cho minh\s+)?(?:tim|mua)\b", q) and not re.search(r"\b(re hon|dat hon)\b", q):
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
        field = ATTRIBUTE_FIELDS.get(term)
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


def apply_turn(conn, catalog, analysis, plan):
    targets = plan.get("targets") or ([plan["target"]] if plan.get("target") else [])
    if targets:
        pairs = [live_target(catalog, target) for target in targets]
        if not all(pairs):
            analysis["clarificationReasons"].append("Biến thể đã chọn không còn khả dụng trong catalog.")
            return
        if plan["purpose"] == "product":
            analysis["productFilters"] = [{"kind": "variant", "id": variant["id"], "name": variant["variantName"]}
                                          for _, variant in pairs]
            analysis["targetOrder"] = [variant["id"] for _, variant in pairs]
            analysis["availability"] = None
            analysis["quantity"] = None
            analysis["price"] = {}
            analysis["hardConstraints"] = {"price": {}, "availability": None, "quantity": None, "productFamily": ()}
            analysis["compare"] = len(pairs) > 1
        return

    inherited = plan.get("inherit")
    if not inherited:
        return
    current = analysis["productFilters"]
    family = analysis["hardConstraints"]["productFamily"]
    prior_family = tuple(inherited.get("family", ()))
    id_kinds = {"category", "product", "variant"}
    # A new family or exact identifier establishes a new search.
    prior_named = any(r["kind"] in id_kinds for r in inherited.get("filters", []))
    if (family and (prior_named or prior_family and tuple(family) != prior_family)
            or any(r["kind"] in id_kinds for r in current)):
        return

    remove = plan.get("remove")
    present_types = {r.get("type") for r in current if r["kind"] == "attribute"}
    active_ids = {row["id"] for key in ("categories", "products", "variants", "values") for row in catalog[key]
                  if row.get("isActive", True)}
    previous = [r for r in inherited.get("filters", [])
                if r["id"] in active_ids and (r["kind"] in id_kinds or r.get("type") not in present_types | {remove})]
    unavailable = [r for r in inherited.get("filters", []) if r["id"] not in active_ids and r.get("type") != remove]
    if unavailable:
        analysis["clarificationReasons"].append("Một điều kiện đã lưu không còn trong catalog. Bạn muốn thay bằng gì?")
    analysis["productFilters"] = [*current, *previous] if remove is None else [
        r for r in (*current, *previous) if r.get("type") != remove
    ]
    replaced = present_types | {remove}
    analysis["softPreferences"] += [r for r in inherited.get("preferences", [])
                                    if r.get("type") not in replaced and r.get("id") in active_ids]
    if remove == "price":
        analysis["price"] = {}
    else:
        analysis["price"] = {**inherited.get("price", {}), **analysis["price"]}
    if remove == "availability":
        analysis["availability"] = None
    else:
        analysis["availability"] = analysis["availability"] or inherited.get("availability")
    analysis["quantity"] = analysis["quantity"] or inherited.get("quantity")
    if plan.get("anchor"):
        reference = live_target(catalog, plan["anchor"])
        price = None
        if reference:
            price = conn.execute('SELECT price FROM public."ProductVariant" WHERE id=%s AND "productId"=%s',
                                 (reference[1]["id"], reference[0]["id"])).fetchone()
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
    if not any((family, prior_family, analysis["productFilters"], analysis["price"], analysis["availability"])):
        analysis["clarificationReasons"].append("Bạn muốn tìm nhóm sản phẩm nào sau khi bỏ điều kiện này?")
    analysis["hardConstraints"] = {"productFamily": family or prior_family, "price": analysis["price"],
                                   "availability": analysis["availability"], "quantity": analysis["quantity"]}


def next_state(state, question, context, response, history_limit, plan):
    result = dict(state)
    if plan.get("reset"):
        for key in ("search", "focus", "displayed", "birth"):
            result.pop(key, None)
    analysis = context.get("analysis", {})
    if "product" in analysis.get("intents", ()) and not analysis.get("needsClarification") and not (
            plan.get("target") or plan.get("targets")):
        filters = [{k: row[k] for k in ("kind", "id", "name", "scope", "type", "code", "domainId") if k in row}
                   for row in analysis["productFilters"]]
        result["search"] = {"filters": filters, "preferences": analysis["softPreferences"],
                            "family": list(analysis["hardConstraints"]["productFamily"]),
                            "price": analysis["price"], "availability": analysis["availability"], "quantity": analysis["quantity"]}
        result.pop("focus", None)
    if analysis.get("birthYear") and not analysis.get("needsClarification"):
        result["birth"] = {field: analysis.get(field) for field in ("birthYear", "birthDate")}
    if plan.get("target") and context.get("status") == "ok":
        result["focus"] = plan["target"]
    if "products" in context:
        result["displayed"] = [{key: row[key] for key in ("productId", "variantId")} for row in response["products"]]
        if len(result["displayed"]) == 1:
            result["focus"] = result["displayed"][0]
    history = state.get("history", [])
    entry = {"question": redact(question), "answer": response["answer"], "status": response["status"],
             "intents": analysis.get("intents", [])}
    result["history"] = [*history[-history_limit:], entry][-history_limit:] if history_limit else []
    result["generationModel"] = response["requestedModel"]
    return result
