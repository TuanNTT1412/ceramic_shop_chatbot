"""Vietnamese query analysis and resolution against the current catalog and Domain KG."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
import re
import unicodedata

from .intent_llm import IntentUnavailable, classify

LIMIT = 2_147_483_647
AMOUNT = r"\d+(?:[.,]\d+)*"
UNIT = r"trieu|nghin|ngan|dong|vnd|tr|k|d"
MONEY = rf"({AMOUNT})\s*({UNIT})\b"
POLICY_PATTERNS = {
    "SHIPPING": r"giao hang|van chuyen|phi ship|phi giao|nhan tai cua hang",
    "PAYMENT": r"thanh toan|chuyen khoan|\bcod\b|tra tien|tien mat",
    "RETURN_REFUND": r"doi tra|tra hang|doi hang|hoan tien|bao hanh|nhan.{0,24}(?:hang vo|bi vo|bi me)",
    "ORDER_CANCELLATION": r"dat hang|huy don|don hang",
}
ROUTES = {
    "care": r"bao quan|ve sinh|soc nhiet|va dap|lau chui|lo vi song|may rua bat|cat giu|rua sach|lam sach|ngam nuoc",
    "knowledge": r"la gi|dinh nghia|phan biet|quy trinh|san xuat|dac diem|lam tu|nguyen lieu|nung o",
    "style": r"phong cach|tham my|noi that|phoi mau|anh sang|trang tri|phong khach|phong an",
    "selection": r"qua tang|lam qua|tan gia|sinh nhat|cong dung|nen chon|chon loai|muc dich|dung de",
    "feng_shui": r"phong thuy|ngu hanh|can chi|nap am|tuong sinh|tuong khac|hop (?:voi )?(?:ban )?menh|menh (?:kim|moc|thuy|hoa|tho)|(?:sinh|tuoi)\s+(?:(?:nam|ngay)\s+)?\d",
}
PRODUCT = r"\b(tim|mua|con hang|het hang|ton kho|gia bao nhieu|san pham nao|co ban)\b"
GREETING = r"(?:xin chao|chao(?: ban| shop| anh| chi)?|hello|hi|cam on)[\s!?.]*"
FAMILIES = {
    "binh": ("binh", "loc binh", "lo hoa"),
    "lo hoa": ("lo hoa", "binh hoa"),
    "am chen": ("am chen", "am tra", "bo tra"),
    "am tra": ("am tra", "bo tra", "am chen"),
    "bo tra": ("bo tra", "am tra"),
    "coc": ("coc", "ly", "tach"),
    "ly": ("ly", "coc", "tach"),
    "tach": ("tach", "coc", "ly"),
    "bat": ("bat", "chen"),
    "dia": ("dia",),
    "chau cay": ("chau cay",),
    "tuong": ("tuong",),
}
GENERIC_CATEGORY = r"\b(binh|lo hoa|am chen|am tra|bo tra|coc|tach|ly|bat|dia|chau cay|tuong)\b"
GIFT = r"\b(qua tang|lam qua|tan gia|qua bien|tang (?!gia\b|ngan sach\b)\w+)\b"
ADVICE = r"\b(goi y|tu van|chon|tim|mua|muon|nen (?:dung|tang)|can)\b"
OCEAN_BLUE_ALIASES = ("Xanh dương", "Xanh lam")
ELEMENT_CONTEXT = r"\b(?:menh|hanh)\s+(?:(?:kim|moc|thuy|hoa|tho)\s+(?:(?:va|hoac|hay)\s+)?)?$"


def fold(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
                   if unicodedata.category(c) != "Mn")


def words(text, *, accents=False):
    normalized = unicodedata.normalize("NFC", text.casefold()) if accents else fold(text)
    return " ".join(re.findall(r"\w+", normalized.replace("_", " ")))


def phrase(text, term):
    return bool(term) and f" {term} " in f" {text} "


def product_family(question):
    plain = words(question)
    for term in sorted(FAMILIES, key=len, reverse=True):
        if phrase(plain, term) and not (term == "bat" and phrase(plain, "may rua bat")):
            return FAMILIES[term]
    return ()


def vnd(number, unit):
    if "." in number and "," in number:
        grouping, decimal = (".", ",") if number.rfind(",") > number.rfind(".") else (",", ".")
        number = number.replace(grouping, "").replace(decimal, ".")
    elif re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", number):
        number = re.sub(r"[.,]", "", number)
    else:
        number = number.replace(",", ".")
    factor = {"trieu": 1_000_000, "tr": 1_000_000, "nghin": 1000, "ngan": 1000, "k": 1000,
              "dong": 1, "vnd": 1, "d": 1}
    value = Decimal(number) * factor[unit]
    if value != value.to_integral_value() or not 0 <= value <= LIMIT:
        raise ValueError
    return int(value)


def price_limits(q):
    interval = re.search(rf"\btu\s+({AMOUNT})\s*({UNIT})?\s*(?:den|toi|-)\s*{MONEY}", q)
    result = {}
    if interval:
        a, left_unit, b, right_unit = interval.groups()
        result.update(min=vnd(a, left_unit or right_unit), max=vnd(b, right_unit),
                      minOperator=">=", maxOperator="<=")
    for m in re.finditer(MONEY, q):
        if interval and interval.start() <= m.start() < interval.end():
            continue
        value = vnd(*m.groups())
        prefix = q[:m.start()]
        comparison = re.search(r"(khoang|tam|xap xi|tren duoi|khong qua|khong vuot qua|toi da|duoi|nho hon|it hon|"
                               r"it nhat|toi thieu|tro len tu|tren|hon|tu|dung|chinh xac|>=|<=|>|<|=)\s*$", prefix)
        operator = comparison[1] if comparison else ""
        if re.match(r"\s+tro len\b", q[m.end():]):
            operator = "it nhat"
        if operator in ("khoang", "tam", "xap xi", "tren duoi"):
            if "target" in result:
                raise ValueError
            result["target"] = value
        elif operator in ("dung", "chinh xac", "="):
            if "min" in result or "max" in result:
                raise ValueError
            result.update(min=value, max=value, minOperator=">=", maxOperator="<=")
        elif operator in ("it nhat", "toi thieu", "tro len tu", "tren", "hon", "tu", ">=", ">"):
            if "min" in result:
                raise ValueError
            result.update(min=value, minOperator=">" if operator in ("tren", "hon", ">") else ">=")
        else:
            if "max" in result:
                raise ValueError
            result.update(max=value, maxOperator="<" if operator in ("duoi", "nho hon", "it hon", "<") else "<=")
    return result


def birth(q, feng):
    match = re.search(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", q)
    if match:
        year, month, day = map(int, match.groups())
    else:
        match = re.search(r"\b(?:ngay\s+)?(\d{1,2})(?:[/.-]|\s+thang\s+)(\d{1,2})(?:[/.-]|\s+nam\s+)(\d{4})\b", q)
        if match:
            day, month, year = map(int, match.groups())
    if match and (feng or re.search(r"\bsinh\b", q)):
        return year, date(year, month, day).isoformat()
    match = re.search(r"\b(?:sinh\s+(?:nam\s+)?|tuoi\s+|nam\s+)(\d{4})\b", q)
    if not match and feng:
        match = re.search(r"\b(\d{4})\b", q)
    return (int(match[1]), None) if match and feng else (None, None)


def resolve(question, domain, catalog):
    normalized = words(question)
    original_tokens = words(question, accents=True).split()
    chosen = []
    lexicon = defaultdict(list)

    def add(row, aliases):
        for alias in dict.fromkeys(words(a, accents=True) for a in aliases if a):
            if alias:
                lexicon[fold(alias)].append((row, alias))

    for key, node in domain.entities.items():
        item = node["properties"]
        aliases = OCEAN_BLUE_ALIASES if key == "Color:xanh-nuoc-bien" else ()
        add({"kind": "domain", "id": key, "type": item["domainType"], "name": item["name"]},
            [item["name"], *item["aliases"], *aliases, key])
    if catalog:
        types = {r["id"]: r for r in catalog["types"]}
        active_products = {r["id"] for r in catalog["products"] if r["isActive"]}
        ocean_blue = []
        for v in catalog["values"]:
            t = types[v["attributeTypeId"]]
            if v["isActive"]:
                mapped = domain.entities.get(v["domainEntityId"]) if v["domainKgVersion"] == domain.version else None
                synonyms = [] if mapped is None else [mapped["properties"]["name"], *mapped["properties"]["aliases"]]
                row = {"kind": "attribute", "id": v["id"], "type": t["code"], "name": v["displayName"],
                       "scope": t["scope"], "cardinality": t["cardinality"], "code": v["code"],
                       "domainId": v["domainEntityId"] if v["domainKgVersion"] == domain.version else None}
                add(row,
                    [v["displayName"], *v["aliases"], *synonyms, v["code"].replace("_", " "),
                     f"{t['code']} {v['code']}"])
                if row["type"] == "COLOR" and (row["code"] == "OCEAN_BLUE" or row["domainId"] == "Color:xanh-nuoc-bien"):
                    ocean_blue.append(row)
        for alias in OCEAN_BLUE_ALIASES:
            if not any(row["kind"] == "attribute" and row["type"] == "COLOR"
                       for row, _ in lexicon[words(alias)]):
                for row in ocean_blue:
                    add(row, [alias])
        for t in types.values():
            add({"kind": "attribute_type", "id": t["id"], "name": t["displayName"], "type": t["code"]},
                [t["displayName"], t["code"]])
        for key, kind in (("categories", "category"), ("products", "product"), ("variants", "variant")):
            for row in catalog[key]:
                label = row.get("name", row.get("variantName"))
                aliases = [label, row["id"]]
                if kind == "product":
                    if not row["isActive"]:
                        continue
                    code = re.match(r"^\[([^\]]+)\]\s*(.+)", label)
                    if code:
                        aliases.extend(code.groups())
                if kind == "variant":
                    if row["productId"] not in active_products:
                        continue
                    if words(label) in {"mac dinh", "default"} or len(words(label)) < 5:
                        aliases = [row["id"]]
                add({"kind": kind, "id": row["id"], "name": label}, aliases)
    for term, candidates in lexicon.items():
        for match in re.finditer(r"(?<!\w)" + re.escape(term) + r"(?!\w)", normalized):
            start, end = match.span()
            index = normalized.count(" ", 0, start)
            original = " ".join(original_tokens[index:index + len(term.split())])
            before = normalized[:start]
            if term == "su" and before.endswith("gom "):
                continue
            exact_groups = {(row["kind"], row.get("type")) for row, alias in candidates if original == alias}
            for row, alias in candidates:
                group = row["kind"], row.get("type")
                if original != alias and (original != term or group in exact_groups):
                    continue
                if term == "do" and (row.get("type"), row.get("code")) in {("COLOR", "RED"), ("Color", None)}:
                    if original != "đỏ" and not (original == "do" and re.search(r"\b(?:mau|men)\s*$", before)):
                        continue
                if row.get("type") == "Element" and not re.search(ELEMENT_CONTEXT, before):
                    if not re.search(r"\b(ngu hanh|tuong sinh|tuong khac)\b", normalized) and normalized != term:
                        continue
                # Keep explicit negation/preferences; colors contained in a longer glaze name are part of the glaze.
                soft = bool(re.search(r"(uu tien|neu co the|thi tot|thich hon|cang tot)\s+(?:\w+\s+){0,3}$", before))
                negative = bool(re.search(r"(khong muon|khong lay|ngoai tru|loai tru|tranh|khong phai)\s+(?:\w+\s+){0,2}$", before))
                chosen.append({**row, "term": term, "start": start, "end": end,
                               "soft": soft, "negative": negative})
    color_cues = {"COLOR": r"\bmau(?: sac)?\s*$", "Color": r"\bmau(?: sac)?\s*$", "GLAZE": r"\b(?:loai )?men\s*$"}
    attribute_spans = {(row["start"], row["end"]) for row in chosen
                       if row.get("type") in color_cues
                       and re.search(color_cues[row["type"]], normalized[:row["start"]])}
    color_spans = {(row["start"], row["end"]) for row in chosen
                   if row["kind"] == "attribute" and row.get("type") == "COLOR"}
    out = []
    for row in sorted(chosen, key=lambda r: (r["start"], -r["end"], r["kind"])):
        if row["kind"] in ("product", "variant") and (row["start"], row["end"]) in attribute_spans:
            continue
        if row["kind"] == "variant" and (row["start"], row["end"]) in color_spans:
            continue
        if row["kind"] in ("attribute", "domain") and any(
                old["kind"] == row["kind"] and old["start"] <= row["start"] and old["end"] >= row["end"]
                and (old["start"], old["end"]) != (row["start"], row["end"]) for old in out):
            continue
        if not any((r["kind"], r["id"], r["start"]) == (row["kind"], row["id"], row["start"]) for r in out):
            out.append(row)
    return out


def analyze_question(question, domain, catalog=None, *, mode="hybrid", classifier=classify, followup=None):
    q = fold(question)
    if re.fullmatch(GREETING, q.strip()):
        return {"intents": ["greeting"], "method": "rule", "needsClarification": False}
    policies = [key for key, pattern in POLICY_PATTERNS.items() if re.search(pattern, q)]
    # Specific intent usually outweighs the generic mention of an order.
    if "ORDER_CANCELLATION" in policies and len(policies) > 1 and not re.search(r"dat hang|huy don", q):
        policies.remove("ORDER_CANCELLATION")
    entities = resolve(question, domain, catalog)
    normalized = words(question)
    color_reply = any(r.get("type") == "Color" and normalized[:r["start"]].strip() in {"mau", "mau sac"}
                      and r["end"] == len(normalized) for r in entities)
    intents = {k for k, regex in ROUTES.items() if re.search(regex, q)}
    if any(e.get("type") in ("CanChi", "NapAm") for e in entities):
        intents.add("feng_shui")
    errors = []
    try:
        prices = price_limits(q)
        if prices.get("min", 0) > prices.get("max", LIMIT):
            raise ValueError
    except (ArithmeticError, ValueError):
        prices = {}
        errors.append("Vui lòng ghi lại khoảng giá bằng đồng Việt Nam.")
    if policies or "chinh sach" in q:
        intents.add("policy")
    order_tracking = re.search(r"\b(tinh trang|trang thai|kiem tra|tra cuu|o dau|den dau)\b.{0,30}\bdon\b|\bdon.{0,25}\b(den dau|o dau)\b", q)
    catalog_exact = any(e["kind"] in ("product", "category", "variant") for e in entities)
    available = "out_of_stock" if re.search(r"het hang|khong con hang", q) else (
        "in_stock" if re.search(r"con hang|co san", q) else None)
    buy_signal = re.search(PRODUCT, q)
    gift_advice = bool(re.search(GIFT, q) and re.search(ADVICE, q))
    if gift_advice:
        intents.update(("selection", "product"))
    select_item = re.search(GENERIC_CATEGORY, q) and re.search(r"goi y|tu van|muon|chon|hop|^co ", q)
    compare_request = bool(re.search(r"so sanh|khac nhau", q) and catalog_exact)
    if ((prices and "policy" not in intents) or available or (catalog_exact and not intents) or compare_request
            or ((buy_signal or select_item) and ("policy" not in intents or re.search(r"\b(mua|tim|con hang)\b", q)))):
        intents.add("product")
    if followup and (followup.get("inherit") or followup.get("purpose") == "product"):
        intents.add("product")
    if not intents and entities and any(e["kind"] == "domain" for e in entities):
        intents.add("knowledge")

    llm_status, mentions, inferred_preferences = "not_needed", [], []
    if mode != "rule":
        try:
            proposal = classifier(question)
            literal = words(question, accents=True)
            grounded = [term for term in proposal["mentions"] if phrase(literal, words(term, accents=True))]
            mentions = grounded
            for concept in proposal["concepts"]:
                if not phrase(literal, words(concept["mention"], accents=True)):
                    continue
                matches = [r for r in resolve(concept["label"], domain, catalog)
                           if r["kind"] == "attribute" and r["term"] == words(concept["label"])]
                if len(matches) == 1:
                    inferred_preferences.append({**matches[0], "soft": True, "evidence": concept["mention"],
                                                 "origin": "llm_inference"})
            intents_from_llm = set(proposal["intents"])
            if mode == "hybrid":
                if "selection" in intents_from_llm and (gift_advice or select_item):
                    intents_from_llm.add("product")
                if "product" in intents_from_llm and gift_advice:
                    intents_from_llm.add("selection")
                if "product" in intents_from_llm and re.search(ROUTES["feng_shui"], q):
                    intents_from_llm.add("feng_shui")
            intents = intents_from_llm
            if not policies and "policy" in intents:
                policies = proposal["policyCodes"]
            if proposal["needsClarification"] and (not intents or "product" in intents and not (
                    catalog_exact or prices or grounded or gift_advice or re.search(GENERIC_CATEGORY, q)
                    or "feng_shui" in intents or followup)):
                errors.append("Bạn có thể nói rõ đối tượng hoặc nhu cầu cần tư vấn không?")
            llm_status = "accepted"
        except IntentUnavailable as exc:
            llm_status = str(exc)

    if order_tracking and llm_status != "accepted":
        return {"intents": ["out_of_scope"], "method": "rule", "needsClarification": False}
    if policies and (mode != "llm" or llm_status != "accepted") and intents <= {"policy", "knowledge"} and "policy" in intents and not re.search(
            r"\b(?:gom|su|men|nguyen lieu|ky thuat|bao quan)\b", q):
        intents.discard("knowledge")

    if color_reply:
        intents.add("product")
        intents.difference_update({"greeting", "out_of_scope"})
    if followup:
        intents.update(followup.get("intents", ()))
        if followup.get("purpose") in {"care", "product"}:
            intents.add(followup["purpose"])
        if followup.get("inherit"):
            intents.add("product")
        if intents - {"greeting", "out_of_scope"}:
            intents.difference_update({"greeting", "out_of_scope"})
    slots = (followup or {}).get("birthSlots")
    if slots is not None:
        year, birthday = slots.get("birthYear"), slots.get("birthDate")
    else:
        try:
            year, birthday = birth(q, "feng_shui" in intents)
        except ValueError:
            year, birthday = None, None
            errors.append("Ngày sinh chưa hợp lệ. Vui lòng nhập ngày/tháng/năm dương lịch.")
        if birthday and re.search(r"am lich|lich am", q):
            errors.append("Vui lòng xác nhận ngày sinh dương lịch để đối chiếu mốc Tết.")
    product = "product" in intents
    excluded = [row for row in entities if row["negative"] and row["kind"] == "attribute"]
    hard = [row for row in entities if row["kind"] in ("attribute", "product", "variant", "category")
            and not row["soft"] and not row["negative"] and not (gift_advice and row.get("type") == "OCCASION")]
    # Terms found only inside exact names are identifiers, not verified product attributes.
    named = [r for r in hard if r["kind"] in ("product", "variant")]
    named_ids = {r["id"] for r in named}
    hard = [r for r in hard if r["kind"] != "attribute" or not any(
        n["start"] <= r["start"] and r["end"] <= n["end"] for n in named)]
    # A traditional palette query establishes an element, not an arbitrary color constraint.
    if "feng_shui" in intents:
        hard = [r for r in hard if not any(e.get("type") in ("NapAm", "CanChi") and e["start"] <= r["start"]
                                          and r["end"] <= e["end"] for e in entities)]
    # The same accented span may resolve to several IDs after accent folding.
    is_comparison = bool(re.search(r"so sanh|khac nhau", q) and len(named_ids) > 1
                         and len({(r["start"], r["end"]) for r in named}) > 1)
    if product:
        groups = defaultdict(set)
        for r in hard:
            if r["kind"] == "attribute" and r["cardinality"] == "SINGLE":
                groups[r["type"]].add(r["code"])
        if any(len(v) > 1 for v in groups.values()) or (len(named_ids) > 1 and not is_comparison):
            errors.append("Bạn muốn chọn giá trị nào trong các thuộc tính hoặc tên vừa nêu?")
        if not (followup and followup.get("remove")) and (
                any(r["negative"] and r["kind"] != "attribute" and not any(
                    a["start"] <= r["start"] and r["end"] <= a["end"] for a in excluded) for r in entities)
                or re.search(r"\b(hoac|hay la)\b", q)
                or not excluded and re.search(r"\b(khong muon|ngoai tru|loai tru)\b", q)):
            errors.append("Vui lòng xác nhận lựa chọn ưu tiên hoặc điều kiện loại trừ.")
        if re.search(r"\b(?:cm|mm|ml|lit|dung tich|chieu cao|chieu rong)\b", q):
            errors.append("Bạn có thể xác nhận yêu cầu về kích thước hoặc dung tích với cửa hàng.")
        if not prices and re.search(r"\b(?:ngan sach|muc gia|duoi|toi da|khong qua|tren)\s+\d", q):
            errors.append("Vui lòng ghi rõ đơn vị ngân sách bằng đồng, nghìn hoặc triệu.")
        if re.search(r"\b(?:so sanh|khac nhau)\b", q) and catalog_exact and not is_comparison:
            errors.append("Bạn muốn so sánh hai sản phẩm hoặc biến thể nào?")
        if not named and re.search(r"\b(?:ma san pham|ma binh|ma bien the)\b", q):
            errors.append("Chưa xác định được mã sản phẩm hoặc biến thể. Bạn kiểm tra lại mã giúp tôi.")
        unresolved_colors = [r for r in entities if r.get("type") == "Color" and not r["soft"] and not r["negative"]
                             and re.search(r"\bmau(?: sac)?\s*$", normalized[:r["start"]])
                             and not any(a["kind"] == "attribute" and a["type"] == "COLOR"
                                         and a["start"] <= r["start"] < a["end"] for a in hard)]
        if unresolved_colors and not named and catalog is not None:
            errors.append("Danh mục hiện chưa có bộ lọc cho màu bạn nêu. Bạn có muốn xem màu khác không?")
        elif re.search(r"\b(?:mau|men)\s+xanh\b", q) and not unresolved_colors and not any(
                r["kind"] == "attribute" and r["type"] in ("COLOR", "GLAZE") and not r["negative"] for r in entities):
            errors.append("Bạn muốn màu hoặc loại men cụ thể nào?")
        if not errors and not followup and not unresolved_colors and not hard and not prices and not available and not gift_advice and not re.search(GENERIC_CATEGORY, q) and "feng_shui" not in intents:
            errors.append("Bạn muốn tìm loại sản phẩm hoặc thuộc tính nào?")
    if re.search(r"\bso sanh\b", q) and product and not is_comparison and not (
            catalog_exact or followup and followup.get("targets")):
        errors.append("Bạn muốn so sánh những sản phẩm hoặc biến thể nào?")
    if not intents:
        if not errors:
            errors.append("Bạn muốn hỏi về đồ gốm, tìm sản phẩm hay hỏi chính sách cửa hàng?")
    explicit_types = {r["type"] for r in hard if r["kind"] == "attribute"}
    soft = [e for e in entities if not e["negative"] and
            (e["soft"] or gift_advice and e.get("type") == "OCCASION")] + [
        e for e in inferred_preferences if e["type"] not in explicit_types
    ]
    return {"intents": sorted(intents), "method": "hybrid" if llm_status == "accepted" and mode != "llm" else
            "llm" if llm_status == "accepted" else "rule", "llmStatus": llm_status,
            "entities": entities, "productFilters": hard if product else [],
            "hardConstraints": {"price": prices, "availability": available, "quantity": quantity(q),
                                "productFamily": product_family(question) if product else ()},
            "softPreferences": soft, "mentions": mentions, "price": prices,
            "availability": available, "quantity": quantity(q), "birthYear": year, "birthDate": birthday,
            "policyCodes": policies, "compare": is_comparison,
            "giftAdvice": gift_advice, "excluded": excluded,
            "needsClarification": bool(errors), "clarificationReasons": list(dict.fromkeys(errors))}


def quantity(q):
    match = re.search(r"\b(\d{1,6})\s*(?:cai|chiec|mon|san pham|bo)\b", q)
    return int(match[1]) if match else None
