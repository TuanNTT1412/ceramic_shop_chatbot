import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from neo4j.exceptions import DriverError

from app.catalog_retrieval import search_products
from pipelines.commerce import BusinessDataError, inventory, lookup_variants, policy_snapshot, request
from pipelines.vector_index.policy import project_publication


class CommerceTests(TestCase):
    def test_http_client_authenticates_and_treats_non_success_as_unavailable(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("X-Internal-Service-Key")))
                success = self.path == "/fixture"
                self.send_response(200 if success else 503)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": success, "data": []}).encode())

            def log_message(self, *_args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict("os.environ", {
                    "POLICY_SERVICE_URL": f"http://127.0.0.1:{server.server_port}",
                    "INTERNAL_SERVICE_KEY": "local-test-key",
                }):
                    self.assertEqual(request("POLICY_SERVICE_URL", "/fixture"), [])
                    with self.assertRaises(BusinessDataError):
                        request("POLICY_SERVICE_URL", "/unavailable")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requests, [("/fixture", "local-test-key"), ("/unavailable", "local-test-key")])

    def test_inventory_batches_deduplicated_ids_and_preserves_zero(self):
        ids = [f"v{i}" for i in range(101)]
        with patch("pipelines.commerce.request", side_effect=[
            [{"variantId": key, "quantity": 0} for key in ids[:100]], [],
        ]) as request:
            actual = inventory([*ids, ids[0]])
        self.assertEqual([len(call.args[2]["variantIds"]) for call in request.call_args_list], [100, 1])
        self.assertEqual(actual["v0"], 0)
        self.assertNotIn("v100", actual)

    def test_product_search_only_matches_explicitly_confirmed_out_of_stock(self):
        catalog = {
            "categories": [{"id": "category", "name": "Vases"}],
            "products": [{"id": "p", "name": "Vase", "categoryId": "category", "isActive": True,
                          "description": None, "widthCm": None, "heightCm": None, "depthCm": None}],
            "variants": [{"id": "v", "productId": "p", "variantName": "Glaze", "price": 200, "imageUrl": None}],
            "product_assignments": [], "variant_assignments": [], "types": [], "values": [],
        }
        criteria = {"productFilters": [], "hardConstraints": {"productFamily": ()},
                    "softPreferences": [], "price": {}, "availability": "out_of_stock", "compare": False}
        with (
            patch("app.catalog_retrieval.neo4j_session", side_effect=DriverError),
            patch("pipelines.commerce.inventory", return_value={"v": 0}),
        ):
            rows, graph_status = search_products(catalog, criteria)
        self.assertEqual(graph_status, "unavailable")
        self.assertEqual([(row["variantId"], row["stockQuantity"], row["inStock"]) for row in rows],
                         [("v", 0, False)])
        with (
            patch("app.catalog_retrieval.neo4j_session", side_effect=DriverError),
            patch("pipelines.commerce.inventory", return_value={}),
        ):
            with self.assertRaises(BusinessDataError):
                search_products(catalog, criteria)

    def test_missing_variant_differs_from_failed_lookup(self):
        with patch("pipelines.commerce.request", return_value=[]):
            self.assertEqual(lookup_variants(["deleted"]), {})
        with patch("pipelines.commerce.request", side_effect=BusinessDataError("offline")):
            with self.assertRaises(BusinessDataError):
                lookup_variants(["deleted"])

    def test_withdrawal_differs_from_failed_policy_read(self):
        with patch("pipelines.commerce.request", return_value={"publication": None, "version": "76"}):
            self.assertEqual(policy_snapshot("policy"), ([], 76))
        with patch("pipelines.commerce.request", return_value={"version": "76"}):
            with self.assertRaises(BusinessDataError):
                policy_snapshot("policy")

    def test_policy_projection_does_not_reconcile_when_owner_is_unavailable(self):
        with (
            patch("pipelines.vector_index.policy.lock_state", return_value={}),
            patch("pipelines.vector_index.policy.require_build"),
            patch("pipelines.vector_index.policy.prepare") as prepare,
            patch("pipelines.commerce.request", side_effect=BusinessDataError("offline")),
        ):
            with self.assertRaises(BusinessDataError):
                project_publication(object(), "policy", object(), policy_snapshot, build_token="fixture")
        prepare.assert_not_called()
