"""Catalog candidate queries and Domain KG evidence traversal."""

from .catalog import customer_offers
from .projection import DOMAIN_NAMESPACE, NAMESPACE


CANDIDATES = """
MATCH (p:CPKGProduct {namespace: $ns})-[:HAS_VARIANT {namespace: $ns}]->
      (v:CPKGProductVariant {namespace: $ns})
MATCH (p)-[:BELONGS_TO_CATEGORY {namespace: $ns}]->(c:CPKGCategory {namespace: $ns})
WHERE (size($categoryIds) = 0 OR c.categoryId IN $categoryIds)
AND (size($productIds) + size($variantIds) = 0 OR p.productId IN $productIds OR v.variantId IN $variantIds)
AND all(f IN $productFilters WHERE EXISTS {
    MATCH (p)-[:HAS_ATTRIBUTE {namespace: $ns}]->(a:CPKGAttributeValue {namespace: $ns})
          -[:BELONGS_TO_TYPE {namespace: $ns}]->(t:CPKGAttributeType {namespace: $ns})
    WHERE t.scope = 'PRODUCT' AND t.code = f[0] AND a.code = f[1]
          AND (NOT $activeValuesOnly OR a.isActive)
}) AND all(f IN $variantFilters WHERE EXISTS {
    MATCH (v)-[:HAS_ATTRIBUTE {namespace: $ns}]->(a:CPKGAttributeValue {namespace: $ns})
          -[:BELONGS_TO_TYPE {namespace: $ns}]->(t:CPKGAttributeType {namespace: $ns})
    WHERE t.scope = 'VARIANT' AND t.code = f[0] AND a.code = f[1]
          AND (NOT $activeValuesOnly OR a.isActive)
})
RETURN p.productId AS productId, v.variantId AS variantId, p.name AS productName,
       v.variantName AS variantName, p.isActive AS indexedIsActive, c.name AS category
ORDER BY productId, variantId
"""

EVIDENCE = """
MATCH (p:CPKGProduct {namespace: $ns, productId: $productId})-[:HAS_VARIANT {namespace: $ns}]->
      (v:CPKGProductVariant {namespace: $ns, variantId: $variantId})
MATCH (owner:CPKGNode)-[:HAS_ATTRIBUTE {namespace: $ns}]->(a:CPKGAttributeValue {namespace: $ns})
      -[:BELONGS_TO_TYPE {namespace: $ns}]->(t:CPKGAttributeType {namespace: $ns})
WHERE owner IN [p, v] AND a.isActive AND t.code = $typeCode AND a.code = $valueCode
MATCH (a)-[:MAPS_TO {namespace: $ns}]->(e:CDKGEntity {namespace: $domain, kgVersion: $version})
MATCH (e)<-[role:SUBJECT|OBJECT]-(claim:CDKGClaim {namespace: $domain, kgVersion: $version})
      -[ev:SUPPORTED_BY]->(chunk:CDKGChunk {namespace: $domain, kgVersion: $version})
      <-[:HAS_CHUNK]-(source:CDKGSource {namespace: $domain, kgVersion: $version})
RETURN DISTINCT e.entityId AS entityId, type(role) AS entityRole, claim.claimId AS claimId,
       claim.predicate AS predicate, claim.statement AS statement, claim.polarity AS polarity,
       claim.scope AS scope, claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claimId, sourceId, chunkId, locators LIMIT $limit
"""


def candidates(tx, *, namespace=NAMESPACE, product_filters=(), variant_filters=(), active_values_only=False,
               category_ids=(), product_ids=(), variant_ids=()):
    return tx.run(CANDIDATES, ns=namespace, productFilters=[list(pair) for pair in product_filters],
                  variantFilters=[list(pair) for pair in variant_filters],
                  activeValuesOnly=active_values_only, categoryIds=list(category_ids),
                  productIds=list(product_ids), variantIds=list(variant_ids)).data()


def evidence(tx, pair, type_code, value_code, version, *, namespace=NAMESPACE, limit=10):
    """Retrieve evidence about a mapped domain term with its scope and source."""
    return tx.run(EVIDENCE, ns=namespace, domain=DOMAIN_NAMESPACE, version=version,
                  productId=pair["productId"], variantId=pair["variantId"],
                  typeCode=type_code, valueCode=value_code, limit=limit).data()


def search_customer(session, catalog, *, namespace=NAMESPACE, product_filters=(), variant_filters=(),
                    min_price=0, max_price=2_147_483_647, limit=20):
    product_filters, variant_filters = tuple(product_filters), tuple(variant_filters)
    pairs = session.execute_read(candidates, namespace=namespace, product_filters=product_filters,
                                 variant_filters=variant_filters, active_values_only=True)
    return customer_offers(catalog, pairs, product_filters, variant_filters,
                           min_price=min_price, max_price=max_price, limit=limit)
