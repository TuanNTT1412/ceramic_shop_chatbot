import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from neo4j.exceptions import ServiceUnavailable
import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from pipelines.product_graph import outbox
from pipelines.product_graph.neo4j_io import (
    current_nodes, ensure_constraint, neo4j_session, reconcile, verify_domain,
)
from pipelines.product_graph.projection import Projection, load_domain, node_key
from pipelines.product_graph.run import DOMAIN_VERSION, PROJECT
from pipelines.product_graph.worker import Config, SYNC_CONSTRAINT, Worker, sync_event


class WorkerTests(TestCase):
    def test_poll_starts_immediately_then_waits_for_3600_seconds(self):
        stop = Event()
        with patch.dict(os.environ, {}, clear=True):
            worker = Worker(None, None, Config.from_env(), stop)
            with patch.object(worker, "drain", return_value={}) as drain, \
                 patch.object(stop, "wait", side_effect=lambda _: stop.set()) as wait:
                worker.run()
            drain.assert_called_once_with()
            wait.assert_called_once_with(3600)


class IntegrationTests(TestCase):
    def setUp(self):
        self.dsn = os.environ.get("CPKG_OUTBOX_TEST_DSN")
        if not self.dsn:
            self.skipTest("requires isolated PostgreSQL and Neo4j")
        params = conninfo_to_dict(self.dsn)
        self.assertEqual(params.get("host"), "127.0.0.1")
        self.assertIn(params.get("hostaddr", "127.0.0.1"), {"127.0.0.1"})
        self.assertTrue(params["dbname"].endswith("_test"))
        self.assertNotIn("service", params)
        self.assertEqual(os.environ.get("CDKG_NEO4J_URI"), "bolt://127.0.0.1:18687")
        self.conn = self.enterContext(self.connection())
        self.ns = "cpkg_outbox_test_" + uuid4().hex
        self.domain = load_domain(PROJECT / "data/releases", DOMAIN_VERSION)
        self.config = Config(batch_size=4, lease_seconds=60, retry_seconds=1, max_attempts=3)
        self.worker = Worker(self.dsn, self.domain, self.config, Event(), no_auth=True, namespace=self.ns)
        self.ids = []
        self.category = str(uuid4())
        self.product = str(uuid4())
        self.variant = str(uuid4())
        self.value = str(uuid4())
        self.addCleanup(self.cleanup)

    @contextmanager
    def connection(self):
        with psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row) as conn:
            conn.execute("SET TIME ZONE 'UTC'")
            yield conn

    def cleanup(self):
        self.conn.execute('DELETE FROM public."OutboxEvent" WHERE id = ANY(%s)', (self.ids,))
        self.conn.execute('DELETE FROM public."Product" WHERE id = %s', (self.product,))
        self.conn.execute('DELETE FROM public."Category" WHERE id = %s', (self.category,))
        self.conn.execute('DELETE FROM public."AttributeValue" WHERE id = %s', (self.value,))
        with neo4j_session(no_auth=True) as session:
            session.execute_write(reconcile, Projection(self.ns, {}, set()))
            session.run("MATCH (n:CPKGSync) WHERE n.key STARTS WITH $prefix DELETE n",
                        prefix=self.ns + "/").consume()

    def enqueue(self, kind, ident, *, removed=False):
        aggregate = ident if kind == "product" else f"catalog:{kind}:{ident}"
        payload = {"schemaVersion": 1, "productId": ident} if kind == "product" else {
            "schemaVersion": 1, "entity": kind, "entityId": ident,
        }
        from psycopg.types.json import Jsonb
        event = str(uuid4())
        self.ids.append(event)
        self.conn.execute("""
            INSERT INTO public."OutboxEvent" (id, "aggregateType", "aggregateId", "aggregateVersion", "eventType", payload)
            VALUES (%s, 'PRODUCT', %s, public.allocate_outbox_version('PRODUCT', %s), %s::public."OutboxEventType", %s)
        """, (event, aggregate, aggregate, "PRODUCT_REMOVED" if removed else "PRODUCT_CHANGED", Jsonb(payload)))
        return event

    def outbox_row(self, event):
        return self.conn.execute('SELECT * FROM public."OutboxEvent" WHERE id=%s', (event,)).fetchone()

    def fixture(self):
        self.conn.execute('INSERT INTO public."Category" (id,name,"updatedAt") VALUES (%s,%s,now())',
                          (self.category, self.category))
        self.conn.execute('INSERT INTO public."Product" (id,name,"categoryId","updatedAt") VALUES (%s,%s,%s,now())',
                          (self.product, "Original", self.category))
        self.conn.execute('INSERT INTO public."ProductVariant" (id,"productId","variantName",price) VALUES (%s,%s,%s,100)',
                          (self.variant, self.product, "Variant"))
        self.conn.execute("""
            INSERT INTO public."AttributeValue" (id,"attributeTypeId",scope,cardinality,code,"displayName","updatedAt")
            SELECT %s,id,scope,cardinality,%s,'Test value',now() FROM public."AttributeType" WHERE code='COLOR'
        """, (self.value, "TEST_" + self.value.replace("-", "")))

    def test_catalog_changes_and_empty_poll(self):
        self.fixture()
        with neo4j_session(no_auth=True) as session:
            before = session.execute_read(verify_domain, self.domain)
        self.enqueue("category", self.category)
        self.enqueue("attribute-value", self.value)
        self.enqueue("product", self.product)
        self.assertEqual(self.worker.drain()["processed"], 3)
        with patch("pipelines.product_graph.worker.neo4j_session") as open_graph:
            self.assertEqual(self.worker.drain()["claimed"], 0)
            open_graph.assert_not_called()
        self.conn.execute("""
            INSERT INTO public."VariantAttributeAssignment" ("variantId","attributeValueId","attributeTypeId",scope,cardinality)
            SELECT %s,id,"attributeTypeId",scope,cardinality FROM public."AttributeValue" WHERE id=%s
        """, (self.variant, self.value))
        self.enqueue("product", self.product)
        self.assertEqual(self.worker.drain()["processed"], 1)

        self.conn.execute('UPDATE public."Product" SET "isActive"=false WHERE id=%s', (self.product,))
        self.conn.execute('UPDATE public."Category" SET name=%s WHERE id=%s', ("Renamed category", self.category))
        self.conn.execute('UPDATE public."AttributeValue" SET aliases=%s,"isActive"=false WHERE id=%s',
                          (["alias"], self.value))
        self.conn.execute('DELETE FROM public."VariantAttributeAssignment" WHERE "variantId"=%s', (self.variant,))
        self.enqueue("category", self.category)
        self.enqueue("attribute-value", self.value)
        self.enqueue("product", self.product)
        self.assertEqual(self.worker.drain()["processed"], 3)
        with neo4j_session(no_auth=True) as session:
            nodes = session.execute_read(current_nodes, self.ns)
            self.assertEqual(len(nodes), 5)
            self.assertFalse(nodes[node_key(self.ns, "products", self.product)]["properties"]["isActive"])
            self.assertEqual(nodes[node_key(self.ns, "categories", self.category)]["properties"]["name"], "Renamed category")
            attr = nodes[node_key(self.ns, "values", self.value)]["properties"]
            self.assertEqual((attr["aliases"], attr["isActive"]), (["alias"], False))
            edge_count = session.run("""
                MATCH (n:CPKGProductVariant {namespace:$ns})-[:HAS_ATTRIBUTE]->()
                RETURN count(*) AS n
            """, ns=self.ns).single()["n"]
            self.assertEqual(edge_count, 0)
            self.assertEqual(session.execute_read(verify_domain, self.domain), before)
        self.conn.execute('DELETE FROM public."Product" WHERE id=%s', (self.product,))
        self.enqueue("product", self.product, removed=True)
        self.assertEqual(self.worker.drain()["processed"], 1)
        with neo4j_session(no_auth=True) as session:
            self.assertEqual(len(session.execute_read(current_nodes, self.ns)), 3)

    def test_retry_expired_lease_and_competing_workers(self):
        event_id = self.enqueue("product", self.product)
        with patch("pipelines.product_graph.worker.neo4j_session", side_effect=ServiceUnavailable("secret endpoint")):
            self.assertEqual(self.worker.drain()["pending"], 1)
        row = self.outbox_row(event_id)
        self.assertEqual((row["status"], row["attempts"]), ("PENDING", 1))
        self.assertNotIn("secret", row["lastError"])
        self.assertGreater(row["nextAttemptAt"], row["createdAt"])
        self.conn.execute('UPDATE public."OutboxEvent" SET "nextAttemptAt"=now() WHERE id=%s', (event_id,))
        def poll():
            with self.connection() as conn:
                return outbox.claim(conn, self.config)[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            owned = [event for batch in pool.map(lambda _: poll(), range(2)) for event in batch if event["id"] == event_id]
        self.assertEqual(len(owned), 1)
        self.conn.execute('UPDATE public."OutboxEvent" SET "leaseUntil"=now() WHERE id=%s', (event_id,))
        fresh = poll()[0]
        self.assertNotEqual(fresh["lockToken"], owned[0]["lockToken"])
        self.assertFalse(outbox.acknowledge(self.conn, owned[0]))
        self.assertEqual(outbox.retry(self.conn, owned[0], self.config, "stale"), "lost_lease")
        self.assertEqual(outbox.retry(self.conn, fresh, self.config, "attempt limit"), "dead")
        self.assertEqual(self.outbox_row(event_id)["status"], "DEAD")

    def test_neo4j_commit_without_ack_and_reverse_version_order(self):
        self.fixture()
        first = self.enqueue("product", self.product)
        self.conn.execute('UPDATE public."Product" SET name=%s WHERE id=%s', ("Newest", self.product))
        second = self.enqueue("product", self.product)
        batch, _ = outbox.claim(self.conn, self.config)
        by_id = {row["id"]: row for row in batch}
        with neo4j_session(no_auth=True) as session:
            ensure_constraint(session)
            session.run(SYNC_CONSTRAINT).consume()
            self.assertEqual(session.execute_write(sync_event, by_id[second], self.conn, self.domain, self.ns), "applied")
            # Simulate a crash after the graph commit. Keep the old version in flight.
            self.conn.execute('UPDATE public."OutboxEvent" SET "leaseUntil"=now() WHERE id=%s', (second,))
            self.assertEqual(self.worker.drain()["already_applied"], 1)
            self.assertEqual(session.execute_write(sync_event, by_id[first], self.conn, self.domain, self.ns),
                             "already_applied")
            self.assertTrue(outbox.acknowledge(self.conn, by_id[first]))
            nodes = session.execute_read(current_nodes, self.ns)
            self.assertEqual(nodes[node_key(self.ns, "products", self.product)]["properties"]["name"], "Newest")
        self.assertEqual((self.outbox_row(first)["status"], self.outbox_row(second)["status"]),
                         ("PROCESSED", "PROCESSED"))
