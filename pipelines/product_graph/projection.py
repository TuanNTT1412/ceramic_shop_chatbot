"""Validate catalog rows and project the fields needed for semantic retrieval."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from pipelines.knowledge_graph.graph import NAMESPACE as DOMAIN_NAMESPACE


NAMESPACE = "ceramic_shop_chatbot_product"
TYPES = {
    "categories": ("CPKGCategory", "categoryId", ("name",)),
    "products": ("CPKGProduct", "productId", ("name", "isActive")),
    "variants": ("CPKGProductVariant", "variantId", ("variantName",)),
    "types": ("CPKGAttributeType", "typeId", ("code", "displayName", "scope", "cardinality")),
    "values": ("CPKGAttributeValue", "valueId", ("code", "displayName", "aliases", "isActive")),
}
DOMAIN_TYPES = {
    "CERAMIC_TYPE": "CeramicType", "MATERIAL": "Material", "GLAZE": "Glaze",
    "COLOR": "Color", "FINISH": "Finish", "STYLE": "Style", "USAGE": "Usage",
    "TECHNIQUE": "ManufacturingProcess",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class DomainRelease:
    version: str
    nodes: list
    edges: list
    entities: dict


def load_domain(releases, version):
    require(re.fullmatch(r"kg-v\d+-[0-9a-f]{20}", version), "Invalid Domain KG version")
    directory = releases / version
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    require(manifest["kgVersion"] == version and manifest["namespace"] == DOMAIN_NAMESPACE
            and manifest["status"] == "passed", "Domain release manifest mismatch")
    tables = []
    for file in ("nodes.jsonl", "relationships.jsonl"):
        data = (directory / file).read_bytes()
        require(sha256(data).hexdigest() == manifest["files"][file], "Domain release checksum mismatch: " + file)
        tables.append(sorted((json.loads(line) for line in data.splitlines()), key=lambda row: row["key"]))
    nodes, edges = tables
    entities = {}
    for node in nodes:
        node["labels"].sort()
        if "CDKGEntity" in node["labels"]:
            entity_id = node["properties"]["entityId"]
            require(entity_id not in entities, "Duplicate Domain entityId")
            entities[entity_id] = node
    stats = manifest["stats"]
    require((len(nodes), len(edges), len(entities)) ==
            (stats["nodes"], stats["edges"], stats["canonicalPublishedEntities"]), "Domain release count mismatch")
    return DomainRelease(version, nodes, edges, entities)


@dataclass(frozen=True)
class Projection:
    namespace: str
    nodes: dict
    edges: set

    def subset(self, product_id):
        """Return the aggregate and its shared dependencies, including a missing product."""
        root = node_key(self.namespace, "products", product_id)
        owners = {root}
        owners.update(dst for rel, src, dst in self.edges if rel == "HAS_VARIANT" and src == root)
        outbound = {edge for edge in self.edges if edge[1] in owners}
        refs = {dst for _, _, dst in outbound} - owners
        value_links = {edge for edge in self.edges if edge[1] in refs}
        refs.update(dst for rel, _, dst in value_links if rel == "BELONGS_TO_TYPE")
        return Projection(self.namespace, {key: self.nodes[key] for key in owners | refs if key in self.nodes},
                          outbound | value_links)

    def counts(self):
        return {
            "nodes": dict(sorted(Counter(n["label"] for n in self.nodes.values()).items())),
            "relationships": dict(sorted(Counter(rel for rel, _, _ in self.edges).items())),
        }


def node_key(namespace, table, ident):
    return f"{namespace}/{table}/{ident}"


def project(catalog, domain, namespace=NAMESPACE):
    tables = {}
    nodes = {}
    edges = set()

    for table, (label, identity, properties) in TYPES.items():
        tables[table] = {}
        for row in catalog[table]:
            ident = row["id"]
            require(isinstance(ident, str) and ident and ident not in tables[table], f"Invalid or duplicate ID: {table}")
            tables[table][ident] = row
            key = node_key(namespace, table, ident)
            nodes[key] = {"label": label, "properties": {
                "key": key, "namespace": namespace, identity: ident,
                **{prop: row[prop] for prop in properties},
            }}

    def link(rel, start, start_id, end, end_id):
        require(start_id in tables[start] and end_id in tables[end], f"Missing reference: {rel}")
        edge = (rel, node_key(namespace, start, start_id), node_key(namespace, end, end_id))
        require(edge not in edges, f"Duplicate reference: {rel}")
        edges.add(edge)

    for row in catalog["products"]:
        link("BELONGS_TO_CATEGORY", "products", row["id"], "categories", row["categoryId"])
    for row in catalog["variants"]:
        link("HAS_VARIANT", "products", row["productId"], "variants", row["id"])

    for row in catalog["values"]:
        link("BELONGS_TO_TYPE", "values", row["id"], "types", row["attributeTypeId"])
        group = tables["types"][row["attributeTypeId"]]
        require((row["scope"], row["cardinality"]) == (group["scope"], group["cardinality"]),
                "AttributeValue scope or cardinality mismatch")
        entity_id, version = row["domainEntityId"], row["domainKgVersion"]
        if entity_id is None and version is None:
            continue
        entity = domain.entities.get(entity_id)
        expected_type = DOMAIN_TYPES.get(group["code"])
        require(version == domain.version and entity is not None and expected_type is not None
                and entity["properties"]["domainType"] == expected_type
                and "CDKG" + expected_type in entity["labels"],
                f"Invalid Domain mapping: {group['code']}/{row['code']} -> {entity_id}")
        edges.add(("MAPS_TO", node_key(namespace, "values", row["id"]), entity["key"]))

    seen = set()
    for table, scope in (("products", "PRODUCT"), ("variants", "VARIANT")):
        assignments = catalog["product_assignments" if scope == "PRODUCT" else "variant_assignments"]
        for row in assignments:
            value = tables["values"].get(row["attributeValueId"])
            require(value and (row["scope"], row["cardinality"], row["attributeTypeId"]) ==
                    (scope, value["cardinality"], value["attributeTypeId"]) and value["scope"] == scope,
                    "AttributeAssignment scope, group or cardinality mismatch")
            group_key = (scope, row["ownerId"], row["attributeTypeId"])
            require(row["cardinality"] != "SINGLE" or group_key not in seen, "Multiple assignments in a SINGLE group")
            seen.add(group_key)
            link("HAS_ATTRIBUTE", table, row["ownerId"], "values", row["attributeValueId"])

    return Projection(namespace, nodes, edges)
