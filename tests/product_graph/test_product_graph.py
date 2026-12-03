import os
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from pipelines.product_graph.catalog import read_catalog
from pipelines.product_graph.neo4j_io import (
    ensure_constraint, import_catalog, neo4j_session, reconcile, update_product,
    verify_domain, verify_projection,
)
from pipelines.product_graph.projection import Projection, load_domain, node_key, project
from pipelines.product_graph.queries import candidates, evidence, search_customer
from pipelines.product_graph.run import DOMAIN_VERSION


RELEASES = Path(__file__).resolve().parents[2] / "data/releases"


def fixture():
    base = {"scope": "VARIANT", "cardinality": "MULTIPLE"}
    return {
        "categories": [{"id": "c", "name": "Category"}],
        "products": [{"id": "p", "name": "Product", "categoryId": "c", "isActive": True},
                     {"id": "legacy", "name": "Legacy", "categoryId": "c", "isActive": False}],
        "variants": [{"id": "a", "productId": "p", "variantName": "A"},
                     {"id": "b", "productId": "p", "variantName": "B"}],
        "types": [dict(base, id="g", code="GLAZE", displayName="Glaze"),
                  dict(base, id="c", code="COLOR", displayName="Color")],
        "values": [
            dict(base, id="ngoc", attributeTypeId="g", code="MEN_NGOC", displayName="Men ngoc",
                 isActive=True, aliases=[], domainEntityId="Glaze:men-ngoc", domainKgVersion=DOMAIN_VERSION),
            dict(base, id="lam", attributeTypeId="g", code="MEN_LAM", displayName="Men lam",
                 isActive=True, aliases=[], domainEntityId=None, domainKgVersion=None),
            dict(base, id="red", attributeTypeId="c", code="RED", displayName="Red",
                 isActive=True, aliases=[], domainEntityId=None, domainKgVersion=None),
        ],
        "product_assignments": [],
        "variant_assignments": [
            dict(base, ownerId="a", attributeTypeId="g", attributeValueId="ngoc"),
            dict(base, ownerId="b", attributeTypeId="g", attributeValueId="lam"),
            dict(base, ownerId="b", attributeTypeId="c", attributeValueId="red"),
        ],
    }


class ProjectionTests(TestCase):
    def setUp(self):
        self.domain = load_domain(RELEASES, DOMAIN_VERSION)
        self.rows = fixture()

    def test_identity_and_links(self):
        graph = project(self.rows, self.domain)
        self.assertEqual(len(graph.nodes), 10)
        self.assertEqual(graph.counts()["relationships"], {
            "BELONGS_TO_CATEGORY": 2, "BELONGS_TO_TYPE": 3, "HAS_ATTRIBUTE": 3,
            "HAS_VARIANT": 2, "MAPS_TO": 1,
        })
        key = node_key(graph.namespace, "variants", "a")
        self.rows["variants"][0]["variantName"] = "Renamed"
        self.assertIn(key, project(self.rows, self.domain).nodes)
        self.assertFalse(any(edge[1] == node_key(graph.namespace, "products", "legacy")
                             and edge[0] == "HAS_ATTRIBUTE" for edge in graph.edges))
        self.assertEqual(len(graph.subset("p").nodes), 9)

    def test_rejects_duplicates_wrong_scope_and_domain_type(self):
        for change, message in [
            (lambda d: d["variants"].append(d["variants"][0]), "duplicate"),
            (lambda d: d["product_assignments"].append(d["variant_assignments"][0]), "scope"),
            (lambda d: d["values"][0].update(domainEntityId="Color:xanh-la-cay"), "Domain mapping"),
            (lambda d: d["values"][0].update(domainKgVersion=None), "Domain mapping"),
        ]:
            with self.subTest(message=message):
                data = deepcopy(self.rows)
                change(data)
                with self.assertRaisesRegex(ValueError, message):
                    project(data, self.domain)

    def test_neo4j_reconcile_same_variant_and_rollback(self):
        if not os.environ.get("CPKG_INTEGRATION"):
            self.skipTest("requires the local Neo4j test connection")
        ns = "cpkg_test_" + uuid4().hex
        graph = project(self.rows, self.domain, ns)
        with neo4j_session(no_auth=True) as session:
            ensure_constraint(session)
            original = session.execute_read(verify_domain, self.domain)
            try:
                def filters(glaze, color=None):
                    pairs = (("GLAZE", glaze),) + ((("COLOR", color),) if color else ())
                    return session.execute_read(candidates, namespace=ns, variant_filters=pairs)

                first = session.execute_write(import_catalog, graph, self.domain)
                self.assertEqual(first["changes"]["nodes_created"], len(graph.nodes))
                self.assertFalse(any(session.execute_write(import_catalog, graph, self.domain)["changes"].values()))
                self.assertEqual(filters("MEN_NGOC", "RED"), [])
                self.assertEqual([x["variantId"] for x in filters("MEN_LAM", "RED")], ["b"])
                proof = session.execute_read(evidence, filters("MEN_NGOC")[0], "GLAZE", "MEN_NGOC",
                                             DOMAIN_VERSION, namespace=ns)
                self.assertTrue(any(row["sourceId"] and row["chunkId"] and row["locators"] for row in proof))

                self.rows["variant_assignments"][2]["ownerId"] = "a"
                changed = project(self.rows, self.domain, ns)
                def fail_after_replacement(tx):
                    update_product(tx, changed, "p")
                    raise RuntimeError("rollback")
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    session.execute_write(fail_after_replacement)
                session.execute_read(verify_projection, graph)
                session.execute_write(update_product, changed, "p")
                session.execute_read(verify_projection, changed)
                self.assertEqual([x["variantId"] for x in filters("MEN_NGOC", "RED")], ["a"])
                self.rows["products"].pop(0)
                self.rows["variants"].clear()
                self.rows["variant_assignments"].clear()
                deleted = project(self.rows, self.domain, ns)
                session.execute_write(update_product, deleted, "p")
                session.execute_read(verify_projection, deleted)
            finally:
                session.execute_write(reconcile, Projection(ns, {}, set()))
            self.assertEqual(session.execute_read(verify_domain, self.domain), original)

    def test_customer_verifies_price_stock_visibility_and_pair_in_postgres(self):
        dsn = os.environ.get("CPKG_TEST_POSTGRES_DSN")
        if not dsn or not os.environ.get("CPKG_INTEGRATION"):
            self.skipTest("requires isolated PostgreSQL and local Neo4j")
        target = conninfo_to_dict(dsn)
        self.assertIn(target.get("host"), {"localhost", "127.0.0.1", "::1"})
        self.assertTrue(target["dbname"].endswith("_test"))
        self.assertNotIn("service", target)
        self.assertIn(target.get("hostaddr", target["host"]), {"localhost", "127.0.0.1", "::1"})
        ns = "cpkg_test_" + uuid4().hex
        category, product, variant, out_of_stock = (str(uuid4()) for _ in range(4))
        with psycopg.connect(dsn, row_factory=dict_row) as conn, neo4j_session(no_auth=True) as session:
            try:
                conn.execute('INSERT INTO public."Category" (id, name, "updatedAt") VALUES (%s,%s,now())',
                             (category, category))
                conn.execute('INSERT INTO public."Product" (id, name, "categoryId", "updatedAt") VALUES (%s,%s,%s,now())',
                             (product, "Test product", category))
                conn.execute('INSERT INTO public."ProductVariant" (id, "productId", "variantName", price, "stockQuantity") '
                             'VALUES (%s,%s,%s,190000,3), (%s,%s,%s,170000,0)',
                             (variant, product, "Available", out_of_stock, product, "Unavailable"))
                rows = read_catalog(conn)
                graph = project(rows, self.domain, ns).subset(product)
                ensure_constraint(session)
                session.execute_write(import_catalog, graph, self.domain)
                def offers(**kwargs):
                    return [r for r in search_customer(session, conn, namespace=ns, **kwargs)
                            if r["productId"] == product]
                self.assertEqual([(r["variantId"], r["price"], r["stockQuantity"]) for r in offers()],
                                 [(variant, 190000, 3)])
                self.assertEqual(offers(max_price=189999), [])
                conn.execute('UPDATE public."ProductVariant" SET price=120000 WHERE id=%s', (variant,))
                self.assertEqual(offers(max_price=120000)[0]["price"], 120000)
                conn.execute('UPDATE public."Product" SET "isActive"=false WHERE id=%s', (product,))
                self.assertEqual(offers(), [])
            finally:
                conn.rollback()
                session.execute_write(reconcile, Projection(ns, {}, set()))
