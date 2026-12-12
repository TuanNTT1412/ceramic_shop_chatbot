"""Verify Product KG candidates against business data."""

from collections import defaultdict

from pipelines.commerce import catalog_offers, confirmed_inventory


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
