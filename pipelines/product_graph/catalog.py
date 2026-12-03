"""Read the live catalog in a consistent, read-only PostgreSQL transaction."""

import os
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pipelines.database_config import load_database_env


@contextmanager
def postgres():
    load_database_env()
    dsn = os.environ.get("CPKG_POSTGRES_DSN")
    if not dsn:
        raise ValueError("CPKG_POSTGRES_DSN is required")
    with psycopg.connect(dsn, connect_timeout=8, row_factory=dict_row) as conn:
        conn.read_only = True
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        yield conn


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


def read_catalog(conn):
    return {key: conn.execute(sql).fetchall() for key, sql in TABLES.items()}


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


OFFER_SQL = """
WITH pairs AS (
    SELECT DISTINCT * FROM jsonb_to_recordset(%s::jsonb)
        AS pair("productId" text, "variantId" text)
)
SELECT p.id AS "productId", v.id AS "variantId", p.name AS "productName", v."variantName",
       c.name AS category, v.price, v."stockQuantity",
       ARRAY(
           SELECT t.code || '/' || av.code
           FROM public."ProductAttributeAssignment" a
           JOIN public."AttributeValue" av ON av.id = a."attributeValueId"
           JOIN public."AttributeType" t ON t.id = a."attributeTypeId"
           WHERE a."productId" = p.id AND av."isActive"
       ) AS "productAttributes",
       ARRAY(
           SELECT t.code || '/' || av.code
           FROM public."VariantAttributeAssignment" a
           JOIN public."AttributeValue" av ON av.id = a."attributeValueId"
           JOIN public."AttributeType" t ON t.id = a."attributeTypeId"
           WHERE a."variantId" = v.id AND av."isActive"
       ) AS "variantAttributes"
FROM pairs
JOIN public."ProductVariant" v ON v.id = pairs."variantId" AND v."productId" = pairs."productId"
JOIN public."Product" p ON p.id = v."productId"
JOIN public."Category" c ON c.id = p."categoryId"
WHERE p."isActive" AND v."stockQuantity" > 0 AND v.price BETWEEN %s AND %s
ORDER BY v.price, v.id
"""


def customer_offers(conn, pairs, product_filters=(), variant_filters=(), *,
                    min_price=0, max_price=2_147_483_647, limit=20):
    """Recheck exact pairs, active assignments and business facts against PostgreSQL."""
    if not (0 <= min_price <= max_price <= 2_147_483_647 and limit > 0):
        raise ValueError("Invalid price bounds or limit")
    if not pairs:
        return []
    pairs = [{"productId": p["productId"], "variantId": p["variantId"]} for p in pairs]
    product_codes = {"/".join(pair) for pair in product_filters}
    variant_codes = {"/".join(pair) for pair in variant_filters}
    offers = []
    for row in conn.execute(OFFER_SQL, (Jsonb(pairs), min_price, max_price)):
        p_codes = row.pop("productAttributes")
        v_codes = row.pop("variantAttributes")
        if product_codes.issubset(p_codes) and variant_codes.issubset(v_codes):
            offers.append(row)
            if len(offers) == limit:
                break
    return offers
