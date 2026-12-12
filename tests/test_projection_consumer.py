import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pika
from neo4j import GraphDatabase

from pipelines import projection_consumer as consumer
from pipelines.commerce import BusinessDataError, CATALOG_KEYS, catalog_projection_snapshot
from pipelines.product_graph import events
from pipelines.vector_index import policy


def message(scope="product-kg", version=9007199254740993):
    source, aggregate, _ = consumer.SCOPES[scope]
    body = {
        "schemaVersion": 1, "source": source, "aggregateType": aggregate, "eventId": source + ":fixture",
        "aggregateId": "fixture", "aggregateVersion": str(version),
        "eventType": "PRODUCT_CHANGED" if source == "catalog" else "STORE_POLICY_PUBLISHED",
        "payload": {"schemaVersion": 1, **({"productId": "fixture"} if source == "catalog" else {
            "policyId": "fixture", "code": "shipping",
        })},
    }
    return json.dumps(body).encode()


class ProjectionTests(TestCase):
    def deliver(self, channel, body, apply, attempt=0):
        return consumer.handle(channel, SimpleNamespace(delivery_tag=3),
                               pika.BasicProperties(headers={"projection-retry": attempt}),
                               body, "product-kg", apply)

    def test_decode_preserves_bigint_and_rejects_invalid_or_wrong_source(self):
        self.assertEqual(consumer.decode(message(), "product-kg")["aggregateVersion"], 9007199254740993)
        for body in (b"{}", message("policy-vector"), message().replace(b'"payload"', b'"missing"')):
            with self.subTest(body=body), self.assertRaises(events.InvalidEvent):
                consumer.decode(body, "product-kg")

    def test_ack_after_commit_and_retry_confirm_before_ack(self):
        channel = Mock()
        apply = Mock(return_value="applied")
        self.deliver(channel, message(), apply)
        channel.basic_ack.assert_called_once_with(3)
        channel.basic_publish.assert_not_called()
        channel.reset_mock()
        apply.side_effect = BusinessDataError("unavailable")
        channel.basic_publish.side_effect = pika.exceptions.NackError([])
        with self.assertRaises(pika.exceptions.NackError):
            self.deliver(channel, message(), apply)
        channel.basic_ack.assert_not_called()
        channel.basic_publish.side_effect = None
        self.deliver(channel, message(), apply, attempt=3)
        self.assertTrue(channel.basic_publish.call_args.args[1].endswith(".dlq"))
        self.assertTrue(channel.basic_publish.call_args.kwargs["mandatory"])
        channel.basic_ack.assert_called_once_with(3)

    def test_catalog_skips_duplicate_or_old_version_and_records_actual_snapshot(self):
        event = consumer.decode(message(version=10), "product-kg")
        snapshot = Mock(return_value=({}, 12))
        with patch.object(events, "lock_and_checkpoint", return_value=("cursor", 12)), \
             patch.object(events, "apply_snapshot") as apply:
            self.assertEqual(events.project_event(None, event, snapshot, None, "test"), "already_applied")
            snapshot.assert_not_called()
            apply.assert_not_called()
        with patch.object(events, "lock_and_checkpoint", return_value=("cursor", 8)), \
             patch.object(events, "apply_snapshot", return_value="applied") as apply:
            self.assertEqual(events.project_event(None, event, snapshot, None, "test"), "applied")
            apply.assert_called_once_with(None, event, "product", "fixture", {}, 12, None, "test", "cursor")
            snapshot.return_value = ({}, 9)
            with self.assertRaisesRegex(ValueError, "behind"):
                events.project_event(None, event, snapshot, None, "test")
            self.assertEqual(apply.call_count, 1)

    def test_catalog_only_accepts_explicit_deletion(self):
        data = {"kind": "category", "id": "id", "version": "10", "deleted": False,
                "catalog": {key: [] for key in CATALOG_KEYS}}
        with patch("pipelines.commerce.request", return_value=data):
            with self.assertRaises(BusinessDataError):
                catalog_projection_snapshot("category", "id")
            data["deleted"] = True
            self.assertEqual(catalog_projection_snapshot("category", "id"), (data["catalog"], 10))

    def test_policy_withdrawal_then_republish_and_ignore_older_event(self):
        tx = Mock()
        tx.run.return_value = MagicMock()
        tx.run.return_value.__iter__.return_value = [{"chunkId": "new", "elementId": "node"}]
        snapshot = Mock()
        encoder = Mock(batch_size=1)
        encoder.embed_documents.return_value = [[1.0]]
        stored = {"old": {}}
        props = {"chunkId": "new"}
        desired = {"new": (props, "new")}
        with patch.object(policy, "lock_state", side_effect=[{}, {"version": 10}, {},
                   {"version": 12}, {}, {"version": 14}]), \
             patch.object(policy, "require_active"), \
             patch.object(policy, "chunk_rows", side_effect=[{}, desired]), \
             patch.object(policy, "prepare", side_effect=[(stored, []), ({}, [(props, "new", None)])]), \
             patch.object(policy, "stored_policy_chunks", side_effect=[{}, {"new": {}}]), \
             patch.object(policy, "write_vectors", return_value=1), \
             patch.object(policy, "reusable", return_value=True):
            snapshot.return_value = ([], 12)
            result = policy.project_publication(tx, "fixture", encoder, snapshot, min_version=11)
            self.assertEqual(result["deleted"], 1)
            self.assertEqual(tx.run.call_args.kwargs["version"], 12)
            snapshot.return_value = ([{"policyId": "fixture"}], 14)
            policy.project_publication(tx, "fixture", encoder, snapshot, min_version=13)
            self.assertEqual(tx.run.call_args.kwargs["version"], 14)
            encoder.embed_documents.assert_called_once_with(["new"])
            self.assertEqual(policy.project_publication(tx, "fixture", encoder, snapshot, min_version=12),
                             {"outcome": "already_applied"})
            self.assertEqual(snapshot.call_count, 2)


class RabbitMQTests(TestCase):
    def test_real_retry_dead_letter_and_redelivery_after_lost_ack(self):
        url = os.environ.get("PROJECTION_TEST_RABBITMQ_URL")
        if not url:
            self.skipTest("requires isolated RabbitMQ on loopback")
        parts = urlsplit(url)
        self.assertIn(parts.hostname, {"localhost", "127.0.0.1", "::1"})
        self.assertEqual(unquote(parts.path), "/ceramic_projection_test")
        config = pika.URLParameters(url)
        queue = "ceramic.test." + uuid4().hex
        scope = "product-kg"

        def receive(channel, destination):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                delivery = channel.basic_get(destination)
                if delivery[0]:
                    return delivery
                time.sleep(0.1)
            self.fail("No delivery from " + destination)

        with patch.object(consumer, "queue_name", return_value=queue):
            with pika.BlockingConnection(config) as conn:
                channel = conn.channel()
                consumer.declare(channel, queue, delays=(150, 150, 150))
                channel.confirm_delivery()
                channel.basic_qos(prefetch_count=1)
                channel.basic_publish("", queue, message(), mandatory=True,
                                      properties=pika.BasicProperties(delivery_mode=2))
                method, _, _ = next(channel.consume(queue, inactivity_timeout=10))
                self.assertIsNotNone(method)
                self.assertFalse(method.redelivered)
                # Simulate commit followed by lost ACK using a closed consumer connection.
            with pika.BlockingConnection(config) as conn:
                channel = conn.channel()
                channel.confirm_delivery()
                channel.basic_qos(prefetch_count=1)
                deliveries = channel.consume(queue, inactivity_timeout=10)
                try:
                    method, properties, body = next(deliveries)
                    self.assertIsNotNone(method)
                    self.assertTrue(method.redelivered)
                    apply = Mock(return_value="already_applied")
                    consumer.handle(channel, method, properties, body, scope, apply)
                    apply.assert_called_once()
                    channel.basic_publish("", queue, message(), mandatory=True,
                                          properties=pika.BasicProperties(delivery_mode=2))
                    apply.side_effect = BusinessDataError("snapshot unavailable")
                    for attempt in range(4):
                        method, props, body = next(deliveries)
                        self.assertIsNotNone(method)
                        self.assertEqual((props.headers or {}).get("projection-retry", 0), attempt)
                        consumer.handle(channel, method, props, body, scope, apply)
                    channel.cancel()
                    method, props, body = receive(channel, queue + ".dlq")
                    self.assertEqual(props.headers["projection-retry"], 3)
                    self.assertEqual(consumer.decode(body, scope)["eventId"], "catalog:fixture")
                    channel.basic_ack(method.delivery_tag)
                finally:
                    for suffix in (".retry.1", ".retry.2", ".retry.3", "", ".dlq"):
                        channel.queue_delete(queue + suffix)


class Neo4jCheckpointTests(TestCase):
    def test_real_graph_commit_replay_and_competing_projection_transactions(self):
        uri = os.environ.get("PROJECTION_TEST_NEO4J_URI")
        if not uri:
            self.skipTest("requires isolated Neo4j on loopback")
        self.assertEqual(uri, "bolt://127.0.0.1:18687")
        namespace = "projection_test_" + uuid4().hex
        event = consumer.decode(message(version=10), "product-kg")
        rows = {key: [] for key in CATALOG_KEYS}
        rows["categories"] = [{"id": "category", "name": "Fixture category"}]
        rows["products"] = [{"id": "fixture", "name": "New", "categoryId": "category", "isActive": True}]
        read = Mock(return_value=(rows, 12))

        with GraphDatabase.driver(uri, auth=None) as driver:
            def apply(event):
                with driver.session() as session:
                    return session.execute_write(events.project_event, event, read, None, namespace)

            try:
                with driver.session() as session:
                    session.run(events.SYNC_CONSTRAINT).consume()
                # The two deliveries compete for the graph lock. Only one needs
                # a snapshot. Replaying after commit behaves the same as lost ACK.
                with ThreadPoolExecutor(max_workers=2) as pool:
                    self.assertCountEqual(list(pool.map(apply, [event, event])), ["applied", "already_applied"])
                self.assertEqual(apply({**event, "aggregateVersion": 11}), "already_applied")
                self.assertEqual(read.call_count, 1)
                read.return_value = (rows, 12)
                with self.assertRaisesRegex(ValueError, "behind"):
                    apply({**event, "aggregateVersion": 13})
                with driver.session() as session:
                    result = session.run("""
                        MATCH (p:CPKGProduct {namespace:$ns}), (c:CPKGSync {namespace:$ns})
                        RETURN p.name AS name, c.version AS version, c.source AS source
                    """, ns=namespace).single(strict=True)
                    self.assertEqual(dict(result), {"name": "New", "version": 12, "source": "catalog"})
            finally:
                with driver.session() as session:
                    session.run("MATCH (n:CPKGNode {namespace:$ns}) DETACH DELETE n", ns=namespace).consume()
                    session.run("MATCH (n:CPKGSync) WHERE n.key STARTS WITH $prefix DELETE n",
                                prefix=namespace + "/").consume()
