"""Match catalog candidates against the current PostgreSQL snapshot."""

from collections import defaultdict
from urllib.parse import quote

from neo4j.exceptions import DriverError, Neo4jError

from pipelines.product_graph.neo4j_io import neo4j_session
from pipelines.product_graph.queries import candidates, evidence

from .query_analysis import LIMIT, fold, phrase, words

OFFERS = """
SELECT p.id AS "productId", v.id AS "variantId", p.name AS "productName",
       v."variantName", p.description, c.id AS "categoryId", c.name AS category,
       v.price, v."stockQuantity", image."imageUrl", p."widthCm", p."heightCm", p."depthCm"
FROM public."Product" p JOIN public."Category" c ON c.id=p."categoryId"
JOIN public."ProductVariant" v ON v."productId"=p.id
LEFT JOIN LATERAL (
    SELECT "imageUrl" FROM public."VariantImage" WHERE "variantId"=v.id
    ORDER BY "isPrimary" DESC, "displayOrder", id LIMIT 1
) image ON true
WHERE p."isActive" AND v.price BETWEEN %s AND %s
  AND (%s::int IS NULL OR v."stockQuantity" >= %s::int)
  AND (%s::text IS DISTINCT FROM 'out_of_stock' OR v."stockQuantity"=0)
ORDER BY v.price, p.id, v.id
"""



def filters(analysis):
    terms = analysis["productFilters"]
    return {scope: {(r["type"], r["code"]) for r in terms if r.get("scope") == scope}
            for scope in ("PRODUCT", "VARIANT")}


def search_products(conn, catalog, analysis, palette=(), limit=5):
    mandatory = filters(analysis)
    expected = {(r["kind"], r["id"]) for r in analysis["productFilters"]}
    categories = {identifier for kind, identifier in expected if kind == "category"}
    product_ids = {identifier for kind, identifier in expected if kind == "product"}
    variant_ids = {identifier for kind, identifier in expected if kind == "variant"}
    family = analysis["hardConstraints"]["productFamily"] if not (categories or product_ids or variant_ids) else ()
    status = "ok"
    try:
        with neo4j_session() as session:
            kg = session.execute_read(candidates, product_filters=sorted(mandatory["PRODUCT"]),
                                      variant_filters=sorted(mandatory["VARIANT"]), active_values_only=True,
                                      category_ids=sorted(categories), product_ids=sorted(product_ids),
                                      variant_ids=sorted(variant_ids))
        kg_ids = {(row["productId"], row["variantId"]) for row in kg}
    except (DriverError, Neo4jError, ValueError):
        status, kg_ids = "unavailable", set()

    types = {t["id"]: t for t in catalog["types"]}
    values = {v["id"]: v for v in catalog["values"] if v["isActive"]}
    assignments = defaultdict(dict)
    for key in ("product_assignments", "variant_assignments"):
        for row in catalog[key]:
            value = values.get(row["attributeValueId"])
            if value:
                attr_type = types[row["attributeTypeId"]]
                pair = (attr_type["code"], value["code"])
                assignments[row["ownerId"]][pair] = {
                    "type": pair[0], "code": pair[1], "name": value["displayName"], "scope": attr_type["scope"],
                }
    soft = {(r["type"], r["code"]) for r in analysis["softPreferences"] if r["kind"] == "attribute"}
    excluded = {(r["type"], r["code"]) for r in analysis.get("excluded", [])}
    palette = set(palette)
    palette_attrs = {(types[v["attributeTypeId"]]["code"], v["code"]) for v in values.values()
                     if v["domainEntityId"] in palette and v["domainKgVersion"] == analysis.get("kgVersion")
                     and types[v["attributeTypeId"]]["code"] == "COLOR"}
    price = analysis["price"]
    lo = price.get("min", 0) + (price.get("minOperator") == ">")
    hi = price.get("max", LIMIT) - (price.get("maxOperator") == "<")
    availability = analysis["availability"]
    at_least = max(1, analysis.get("quantity") or 0) if availability == "in_stock" or analysis.get("quantity") else None
    if lo > hi or (at_least is not None and availability == "out_of_stock"):
        return [], status
    rows = []
    for item in conn.execute(OFFERS, (lo, hi, at_least, at_least, availability)):
        pid, vid = item["productId"], item["variantId"]
        if analysis["compare"]:
            if (product_ids or variant_ids) and pid not in product_ids and vid not in variant_ids:
                continue
        elif (product_ids and pid not in product_ids) or (variant_ids and vid not in variant_ids):
            continue
        if categories and item["categoryId"] not in categories:
            continue
        if family and not any(phrase(words(item["productName"]), term) for term in family):
            continue
        attributes = assignments[pid].keys() | assignments[vid].keys()
        if excluded.intersection(attributes):
            continue
        if not mandatory["PRODUCT"] <= assignments[pid].keys() or not mandatory["VARIANT"] <= assignments[vid].keys():
            continue
        if palette and not palette_attrs.intersection(attributes):
            continue
        item["attributes"] = sorted([*assignments[pid].values(), *assignments[vid].values()],
                                    key=lambda a: (a["scope"], a["type"], a["code"]))
        item["url"] = "/products/" + quote(pid, safe="")
        item["currency"] = "VND"
        item["inStock"] = item["stockQuantity"] > 0
        item["verifiedBy"] = "postgresql"
        item["productKgCandidate"] = (pid, vid) in kg_ids
        constraints = soft.intersection(attributes) | palette_attrs.intersection(attributes)
        if analysis.get("giftAdvice") and not family and not expected and not any(
                kind == "OCCASION" for kind, _ in constraints):
            continue
        if item["description"] and len(item["description"]) > 800:
            item["description"] = item["description"][:800]
            item["descriptionExcerpt"] = True
        rows.append(((-len(constraints), not item["inStock"], item["price"], pid, vid), item))
    ordered = [row for _, row in sorted(rows, key=lambda x: x[0])]
    if analysis["compare"]:
        result = []
        for identifier in sorted(variant_ids | product_ids):
            match = next((row for row in ordered if identifier in (row["variantId"], row["productId"])), None)
            if match and match not in result:
                result.append(match)
        return result[:limit], status
    if analysis.get("giftAdvice"):
        by_product = {}
        for row in ordered:
            by_product.setdefault(row["productId"], row)
        ordered = list(by_product.values())
    return ordered[:limit], status


def mapped_evidence(pair, analysis):
    mapped = {(r["type"], r["code"]) for r in analysis["productFilters"] if r.get("domainId")}
    actual = {(r["type"], r["code"]) for r in pair["attributes"]}
    if not (mapped & actual) or not pair["productKgCandidate"]:
        return []
    with neo4j_session() as session:
        rows = []
        for type_code, value_code in sorted(mapped & actual)[:2]:
            rows.extend(session.execute_read(evidence, pair, type_code, value_code,
                                             analysis["kgVersion"], limit=4))
    return rows
