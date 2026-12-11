"""Catalog verification and legacy aggregate reads for projection tests."""

from collections import defaultdict

from pipelines.commerce import catalog_offers, confirmed_inventory


TABLES = {
    "categories": 'SELECT id, name FROM public."Category"',
    "products": 'SELECT id, name, "categoryId", "isActive" FROM public."Product"',
    "variants": 'SELECT id, "productId", "variantName" FROM public."ProductVariant"',
    "types": 'SELECT id, code, "displayName", scope, cardinality FROM public."AttributeType"',
    "values": '''SELECT id, "attributeTypeId", code, "displayName", scope, cardinality,
                        aliases, "isActive", "domainEntityId", "domainKgVersion"
                 FROM public."AttributeValue"''',
    "product_assignments": '''SELECT "productId" AS "ownerId", "attributeTypeId",
                                     "attributeValueId", scope, cardinality
                              FROM public."ProductAttributeAssignment"''',
    "variant_assignments": '''SELECT "variantId" AS "ownerId", "attributeTypeId",
                                     "attributeValueId", scope, cardinality
                              FROM public."VariantAttributeAssignment"''',
}


def read_aggregate(conn, kind, ident):
    """Read one Product or one shared catalog record and its projection dependencies."""
    if kind == "product":
        predicates = {
            "products": "id = %s",
            "categories": 'id IN (SELECT "categoryId" FROM products)',
            "variants": '"productId" IN (SELECT id FROM products)',
            "product_assignments": '"ownerId" IN (SELECT id FROM products)',
            "variant_assignments": '"ownerId" IN (SELECT id FROM variants)',
            "values": ('id IN (SELECT "attributeValueId" FROM product_assignments '
                       'UNION SELECT "attributeValueId" FROM variant_assignments)'),
            "types": 'id IN (SELECT "attributeTypeId" FROM values_rows)',
        }
    elif kind == "category":
        predicates = {"categories": "id = %s"}
    elif kind == "attribute-value":
        predicates = {"values": "id = %s", "types": 'id IN (SELECT "attributeTypeId" FROM values_rows)'}
    else:
        raise ValueError("Unsupported catalog aggregate")
    names = {key: "values_rows" if key == "values" else key for key in predicates}
    ctes = ", ".join(
        f"{names[key]} AS (SELECT * FROM ({TABLES[key]}) AS rows WHERE {where})"
        for key, where in predicates.items()
    )
    fields = ", ".join(
        f"'{key}', COALESCE((SELECT jsonb_agg(to_jsonb(t)) FROM {name} t), '[]'::jsonb)"
        for key, name in names.items()
    )
    found = conn.execute(f"WITH {ctes} SELECT jsonb_build_object({fields}) AS catalog", (ident,)).fetchone()["catalog"]
    return {key: found.get(key, []) for key in TABLES}


def customer_offers(catalog, pairs, product_filters=(), variant_filters=(), *,
                    min_price=0, max_price=2_147_483_647, limit=20):
    """Recheck exact graph pairs, active assignments, prices and confirmed stock."""
    if not (0 <= min_price <= max_price <= 2_147_483_647 and limit > 0):
        raise ValueError("Invalid price bounds or limit")
    pairs = {(row["productId"], row["variantId"]) for row in pairs}
    if not pairs:
        return []
    types = {row["id"]: row["code"] for row in catalog["types"]}
    values = {row["id"]: row["code"] for row in catalog["values"] if row["isActive"]}
    assignments = {}
    for key in ("product_assignments", "variant_assignments"):
        by_owner = defaultdict(set)
        for row in catalog[key]:
            if row["attributeValueId"] in values:
                by_owner[row["ownerId"]].add((types[row["attributeTypeId"]], values[row["attributeValueId"]]))
        assignments[key] = by_owner
    product_codes, variant_codes = set(product_filters), set(variant_filters)
    candidates = [
        row for row in catalog_offers(catalog, min_price, max_price)
        if (row["productId"], row["variantId"]) in pairs
        and product_codes <= assignments["product_assignments"][row["productId"]]
        and variant_codes <= assignments["variant_assignments"][row["variantId"]]
    ]
    stock = confirmed_inventory(row["variantId"] for row in candidates)
    fields = ("productId", "variantId", "productName", "variantName", "category", "price")
    ordered = sorted(candidates, key=lambda row: (row["price"], row["variantId"]))
    return [{key: row[key] for key in fields} | {"stockQuantity": stock[row["variantId"]]}
            for row in ordered if stock[row["variantId"]] > 0][:limit]
