import json
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unicodedata import normalize
from unittest import TestCase
from unittest.mock import patch

from neo4j.exceptions import DriverError

from app.answer import evidence_bank, render
from app.chat import chat
from app.conversation import birth_parts, fill_birth, plan_turn
from app.intent_llm import IntentUnavailable
from app.llm_provider import ProviderError
from app.query_analysis import analyze_question
from app.question import build_context
from pipelines.product_graph.run import DOMAIN_VERSION
from pipelines.vector_index.domain import load_release


DOMAIN = SimpleNamespace(entities={}, version="test")
CATALOG = {
    "types": [{"id": "color", "code": "COLOR", "scope": "VARIANT", "cardinality": "SINGLE",
               "displayName": "Màu sắc"}],
    "values": [{"id": "red", "code": "RED", "displayName": "Đỏ", "aliases": [],
                "attributeTypeId": "color", "isActive": True, "domainEntityId": None, "domainKgVersion": None}],
    "categories": [], "products": [], "variants": [],
}


class ChatRegressionTests(TestCase):
    def test_hybrid_policy_uses_valid_openai_or_falls_back_on_intent_errors(self):
        question = "Theo chính sách giao hàng, phí giao hàng cho mỗi đơn là bao nhiêu?"
        valid = json.dumps({
            "intents": ["policy"], "mentions": ["phí giao hàng"], "concepts": [],
            "policyCodes": ["SHIPPING"], "needsClarification": False, "continuation": False,
            "resolvedQuestion": question, "missingInformation": "", "action": "new_task",
        })
        for output, error, method, status in (
            (valid, None, "hybrid", "accepted"),
            ('{"intents":["policy"]}', None, "rule", "invalid_output"),
            (None, ProviderError("provider_unavailable"), "rule", "provider_unavailable"),
        ):
            with self.subTest(status=status), \
                 patch.dict(os.environ, {"CHAT_LLM_PROVIDER": "openai"}), \
                 patch("app.intent_llm.complete", return_value=output, side_effect=error) as classify, \
                 patch("app.question.current_release", return_value=(DOMAIN,)), \
                 patch("app.question.knowledge", return_value=([], {})), \
                 patch("app.question.policy_evidence", return_value=([{"policyCode": "SHIPPING"}], [], "ok")) as lookup:
                context = build_context(question, mode="hybrid")
                classify.assert_called_once()
                lookup.assert_called_once_with(question, ["SHIPPING"])
                self.assertEqual(context["status"], "ok")
                self.assertEqual(context["analysis"]["method"], method)
                self.assertEqual(context["analysis"]["llmStatus"], status)

    def test_hybrid_does_not_guess_policy_topic_when_openai_fails(self):
        for question in ("Phí đó là bao nhiêu?", "Chính sách bên mình thế nào?",
                         "Chính sách giao hàng và đổi trả thế nào?"):
            with self.subTest(question=question), \
                 patch.dict(os.environ, {"CHAT_LLM_PROVIDER": "openai"}), \
                 patch("app.intent_llm.complete", side_effect=ProviderError("provider_unavailable")), \
                 patch("app.question.current_release", return_value=(DOMAIN,)), \
                 patch("app.question.policy_evidence") as lookup:
                with self.assertRaises(ProviderError) as caught:
                    build_context(question, mode="hybrid")
                self.assertEqual(caught.exception.reason, "provider_unavailable")
                lookup.assert_not_called()

    def test_policy_does_not_fall_back_in_llm_mode_or_on_auth_error(self):
        question = "Theo chính sách giao hàng, phí giao hàng cho mỗi đơn là bao nhiêu?"
        for mode, reason in (("llm", "provider_unavailable"), ("hybrid", "authentication_failed")):
            with self.subTest(mode=mode, reason=reason), \
                 patch.dict(os.environ, {"CHAT_LLM_PROVIDER": "openai"}), \
                 patch("app.intent_llm.complete", side_effect=ProviderError(reason)), \
                 patch("app.question.current_release", return_value=(DOMAIN,)), \
                 patch("app.question.policy_evidence") as lookup:
                with self.assertRaises(ProviderError) as caught:
                    build_context(question, mode=mode)
                self.assertEqual(caught.exception.reason, reason)
                lookup.assert_not_called()

    def test_partial_birth_survives_reload_and_requires_only_year(self):
        with patch("app.question.current_release", return_value=(DOMAIN,)), \
             patch("app.question.classify", side_effect=IntentUnavailable("rate_limited")), \
             patch("app.question.catalog_snapshot", return_value=CATALOG):
            first = chat("Tôi cần tìm đồ gốm hợp mệnh.")
            partial = chat("Ngày 2 tháng 1.", conversation=json.loads(json.dumps(first["conversationState"])))
        self.assertEqual(partial["status"], "needs_clarification")
        self.assertEqual(partial["clarification"], ["Bạn sinh năm nào?"])
        saved = json.loads(json.dumps(partial["conversationState"]))
        self.assertEqual(saved["birth"], {"birthDay": 2, "birthMonth": 1})
        self.assertEqual(saved["pending"]["missingSlots"], ["birthYear"])
        birth, missing, prompt = fill_birth(saved["birth"], birth_parts("2002", allow_bare_year=True))
        self.assertEqual((birth["birthDate"], missing, prompt), ("2002-01-02", [], None))

    def test_invalid_date_keeps_unaffected_year(self):
        birth, missing, prompt = fill_birth({"birthYear": 2001}, birth_parts("29/2"))
        self.assertEqual(birth, {"birthYear": 2001})
        self.assertEqual(missing, ["birthDay", "birthMonth"])
        self.assertIn("chưa hợp lệ", prompt)

    def test_partial_numeric_date_with_day_prefix(self):
        self.assertEqual(birth_parts("ngày 2/1"), {"birthDay": 2, "birthMonth": 1})

    def test_compare_remembers_first_displayed_variant_while_waiting(self):
        shown = [{"variantId": "v1"}, {"variantId": "v2"}]
        _, first = plan_turn("So sánh sản phẩm thứ nhất", {"displayed": shown})
        self.assertEqual(first["comparisonTargets"], shown[:1])
        _, second = plan_turn("Sản phẩm thứ hai", {"displayed": shown, "pending": first})
        self.assertEqual(second["targets"], shown)

    def test_do_gom_is_not_red_but_explicit_red_is_kept(self):
        for text, expected in (("Tìm đồ gốm trang trí", []), ("Tìm đồ gốm màu đỏ", ["RED"]),
                               ("Tim do gom mau do", ["RED"])):
            result = analyze_question(text, DOMAIN, CATALOG, mode="rule")
            self.assertEqual([row["code"] for row in result["productFilters"]], expected)

    def test_feng_shui_without_birth_blocks_retrieval_even_when_intent_provider_fails(self):
        with patch("app.question.current_release", return_value=(DOMAIN,)), \
             patch("app.question.classify", side_effect=IntentUnavailable("rate_limited")) as classify, \
             patch("app.question.catalog_snapshot", return_value=CATALOG), \
             patch("app.question.search_products") as search, patch("app.question.knowledge") as knowledge:
            result = build_context("Tôi cần tìm đồ gốm hợp với mệnh của bản thân.", mode="hybrid")
        self.assertEqual(result["status"], "needs_clarification")
        self.assertEqual(result["analysis"]["llmStatus"], "rate_limited")
        classify.assert_called_once()
        search.assert_not_called()
        knowledge.assert_not_called()

    def test_budget_followup_retains_search_without_provider(self):
        search = {"family": ["am tra"], "price": {}}
        _, plan = plan_turn("Dưới 700 nghìn", {"search": search})
        self.assertEqual(plan["inherit"], search)

    def test_generic_reply_recovers_pending_gift_request(self):
        state = {"pending": {"question": "Tư vấn ấm chén tặng sếp.", "intents": ["selection", "product"]}}
        with patch("app.question.current_release", return_value=(DOMAIN,)), \
             patch("app.question.catalog_snapshot", return_value=CATALOG), \
             patch("app.question.knowledge", return_value=([], {})), \
             patch("app.question.search_products", return_value=([], "ok")):
            result = build_context("Tôi muốn hỏi về đồ gốm.", mode="rule", conversation={"state": state})
        self.assertIn("am chen", result["analysis"]["hardConstraints"]["productFamily"])
        self.assertEqual(result["status"], "no_matching_product")

    def test_unpublished_policy_is_not_replaced_by_ceramics_knowledge(self):
        with patch("app.question.current_release", return_value=(DOMAIN,)), \
             patch("app.question.knowledge", return_value=([], {})) as knowledge, \
             patch("app.question.policy_evidence", return_value=([], ["RETURN_REFUND"], "unpublished")):
            result = build_context("Chính sách đổi trả của cửa hàng là gì?", mode="rule")
        self.assertEqual(result["analysis"]["intents"], ["policy"])
        self.assertEqual(result["status"], "unpublished_policy")
        self.assertNotIn("knowledgeEvidence", result)
        self.assertEqual(knowledge.call_args.args[1]["intents"], ["policy"])

    def test_default_intent_calls_provider_for_simple_knowledge_question(self):
        with patch("app.question.current_release", return_value=(DOMAIN,)), \
             patch("app.question.classify", side_effect=IntentUnavailable("timeout")) as classify, \
             patch("app.question.knowledge", return_value=([], {})):
            build_context("Men gốm là gì?", mode="hybrid")
        classify.assert_called_once()

    def test_food_warning_is_context_sensitive(self):
        bank = {"K1": ({"type": "knowledge", "answerConstraints": ["verify_product_food_contact_and_use"]}, {})}
        points = [{"text": "Nội dung tư vấn.", "supports": {"K1": "Bằng chứng"}}]
        for question, expected in (("Chọn bình trang trí", False), ("Dùng cốc trong lò vi sóng?", True)):
            answer, _ = render({"question": question}, [], points, bank)
            self.assertEqual("trước khi dùng với thực phẩm" in answer, expected)


class ConversationRoutingTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.release = load_release(DOMAIN_VERSION)
        domain = self.release[0]
        ids = {node["properties"]["name"]: key for key, node in domain.entities.items()
               if node["properties"]["domainType"] == "Color"}
        colors = [("red", "RED", "Đỏ", ids["Đỏ"]), ("blue", "BLUE", "Xanh dương", ids["Xanh nước biển"]),
                  ("green", "GREEN", "Xanh lá", ids["Xanh lá cây"])]
        catalog = {
            "types": [*CATALOG["types"], {"id": "usage", "code": "USAGE", "scope": "PRODUCT",
                                           "cardinality": "MULTIPLE", "displayName": "Công dụng"}],
            "values": [CATALOG["values"][0] | {"id": ident, "code": code, "displayName": label,
                                               "domainEntityId": key, "domainKgVersion": domain.version}
                       for ident, code, label, key in colors] + [
                           CATALOG["values"][0] | {"id": "flowers", "code": "FLOWERS", "displayName": "Cắm hoa",
                                                   "attributeTypeId": "usage"}],
            "categories": [{"id": "vases", "name": "Bình gốm"}],
            "products": [{"id": "vase", "name": "Bình dáng trụ", "categoryId": "vases", "isActive": True,
                          "description": None, "widthCm": None, "heightCm": None, "depthCm": None}],
            "variants": [{"id": ident + "-vase", "productId": "vase", "variantName": label,
                          "price": 320_000, "imageUrl": None} for ident, _, label, _ in colors],
            "product_assignments": [{"ownerId": "vase", "attributeValueId": "flowers", "attributeTypeId": "usage"}],
            "variant_assignments": [{"ownerId": ident + "-vase", "attributeValueId": ident, "attributeTypeId": "color"}
                                    for ident, _, _, _ in colors],
        }
        stack.enter_context(patch.dict(os.environ, {"INTENT_MODE": "hybrid", "CHAT_LLM_PROVIDER": "openai",
                                                  "OPENAI_GENERATION_MODEL": "gpt-6-luna"}))
        stack.enter_context(patch("app.question.current_release", return_value=self.release))
        stack.enter_context(patch("app.question.catalog_snapshot", return_value=catalog))
        self.catalog = catalog
        stack.enter_context(patch("app.catalog_retrieval.neo4j_session", side_effect=DriverError))
        stack.enter_context(patch("app.question.search_domain_chunks", side_effect=DriverError))
        stack.enter_context(patch("app.question.related_claims", side_effect=DriverError))
        stack.enter_context(patch("app.question.mapped_evidence", return_value=[]))
        stack.enter_context(patch("pipelines.commerce.inventory",
                                  side_effect=lambda ids: {variant: 3 for variant in ids}))
        stack.enter_context(patch("app.query_analysis.classify", side_effect=AssertionError("Unexpected LLM call")))
        self.classify = stack.enter_context(patch("app.question.classify"))
        self.feng = stack.enter_context(patch("app.question.neo4j_session")).return_value.__enter__.return_value
        self.feng.execute_read.side_effect = lambda fn, *args: fn(None, *args)
        self.graph = stack.enter_context(patch("app.knowledge_retrieval.claims"))
        self.policy = stack.enter_context(patch("app.question.policy_evidence"))
        stack.enter_context(patch("app.chat.complete", side_effect=self.grounded_reply))

    @staticmethod
    def grounded_reply(_model, messages, **_options):
        payload = json.loads(messages[-1]["content"])
        evidence = next((row for row in payload["evidence"] if row["id"].startswith(("K", "S", "G"))), None)
        if not evidence:
            return '{"points":[]}'
        quote = evidence["text"].strip().split("\n", 1)[0][:140]
        return json.dumps({"points": [{"text": quote, "supports": [{"id": evidence["id"], "quote": quote}]}]})

    def propose(self, *intents, continuation=False, action="new_task", policy=()):
        self.classify.return_value = {
            "intents": list(intents), "mentions": [], "concepts": [], "policyCodes": list(policy),
            "needsClarification": False, "continuation": continuation, "action": action,
            "resolvedQuestion": "", "missingInformation": "",
        }

    def test_diacritics_alias_slot_replacement_and_reference(self):
        self.propose("product")
        first = chat("Tìm bình cắm hoa dưới 500k")
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["conversationState"]["search"]["price"]["max"], 500_000)
        self.assertEqual({row["code"] for row in first["conversationState"]["search"]["filters"]}, {"FLOWERS"})
        self.propose("out_of_scope")
        second = chat("Tôi thích màu đỏ", conversation=first["conversationState"])
        self.assertEqual(second["status"], "ok")
        search = second["conversationState"]["search"]
        self.assertEqual(search["price"]["max"], 500_000)
        self.assertEqual({row["code"] for row in search["filters"]}, {"FLOWERS", "RED"})
        self.assertEqual(second["conversationState"]["purpose"], first["conversationState"]["purpose"])
        self.assertEqual([p["variantId"] for p in second["products"]], ["red-vase"])
        self.propose("product", continuation=True, action="reference")
        reference = chat("Mẫu đó còn hàng không?", conversation=second["conversationState"])
        self.assertEqual([p["variantId"] for p in reference["products"]], ["red-vase"])
        self.assertEqual(reference["conversationState"]["focus"]["variantId"], "red-vase")
        _, color_plan = plan_turn("Mẫu đỏ", second["conversationState"])
        self.assertNotIn("target", color_plan)
        self.assertEqual(self.classify.call_count, 3)
        self.propose("product")
        blue = chat(normalize("NFD", "Tôi muốn bình màu xanh dương"))
        self.assertEqual(blue["clarification"], [])
        self.assertEqual([row["code"] for row in blue["conversationState"]["search"]["filters"]], ["BLUE"])
        self.assertEqual([p["variantId"] for p in blue["products"]], ["blue-vase"])

    def test_llm_mode_prefers_valid_intent_over_route_keywords(self):
        self.propose("care")
        context = build_context("Tìm hiểu cách bảo quản bình dưới 500k", mode="llm")
        self.assertEqual(context["analysis"]["intents"], ["care"])
        self.assertEqual(context["analysis"]["method"], "llm")
        self.classify.assert_called_once()

    def test_new_gift_search_relaxed_occasion_and_color_priority(self):
        green = next(row for row in self.catalog["values"] if row["id"] == "green")
        occasion = self.catalog["types"][1] | {"id": "occasion", "code": "OCCASION", "displayName": "Dịp"}
        self.catalog["types"].append(occasion)
        self.catalog["values"].append({
            "id": "birthday", "code": "BIRTHDAY", "displayName": "Sinh nhật", "aliases": [],
            "attributeTypeId": "occasion", "isActive": True, "domainEntityId": None, "domainKgVersion": None,
        })
        self.feng.execute_read.side_effect = None
        self.feng.execute_read.return_value = ([], [green["domainEntityId"]], None, None)
        self.propose("product")
        first = chat("Tìm đồ gốm màu xanh dương")
        self.propose("feng_shui", "product", "selection", continuation=True, action="add_information")
        gift = chat("Tôi muốn tìm sản phẩm tặng sếp dịp sinh nhật, sếp tôi mệnh Mộc, ngân sách khoảng 1 triệu.",
                    conversation=first["conversationState"])
        self.assertEqual(gift["status"], "ok")
        self.assertEqual([row["variantId"] for row in gift["products"]], ["green-vase"])
        self.assertEqual([row["code"] for row in gift["conversationState"]["search"]["preferences"]
                          if row.get("type") == "OCCASION" and row["kind"] == "attribute"], ["BIRTHDAY"])
        self.propose("feng_shui", "product", "selection", continuation=True, action="replace_slot")
        relaxed = chat("Nếu không có món gắn dịp sinh nhật thì cứ gợi ý đồ gốm hợp mệnh Mộc, vẫn khoảng 1 triệu.",
                       conversation=gift["conversationState"])
        self.assertEqual(relaxed["status"], "ok")
        self.assertFalse(any(row.get("type") == "OCCASION"
                             for row in relaxed["conversationState"]["search"]["preferences"]))
        self.assertEqual(relaxed["conversationState"]["search"]["price"], {"target": 1_000_000})
        conflict = chat("Vậy thêm điều kiện hợp mệnh Mộc", conversation=first["conversationState"])
        self.assertEqual(conflict["clarification"], ["Bạn muốn giữ màu đã chọn hay ưu tiên màu hợp mệnh?"])
        chose = chat("Ưu tiên màu hợp mệnh", conversation=conflict["conversationState"])
        self.assertEqual([row["variantId"] for row in chose["products"]], ["green-vase"])
        self.assertEqual(chose["conversationState"]["search"]["filters"], [])

        kept = chat("Giữ màu đã chọn", conversation=conflict["conversationState"])
        self.assertEqual([row["variantId"] for row in kept["products"]], ["blue-vase"])

    def test_color_followup_retains_original_price_limit(self):
        self.propose("product")
        first = chat("Tìm bình dưới 500k")
        self.propose("product", continuation=True, action="add_information")
        second = chat("Tôi thích màu đỏ", conversation=first["conversationState"])
        search = second["conversationState"]["search"]
        self.assertEqual(search["price"], {"max": 500_000, "maxOperator": "<"})
        self.assertEqual([row["code"] for row in search["filters"]], ["RED"])

    def test_budget_modes_updates_and_conditional_relaxation(self):
        from app.query_analysis import fold, price_limits
        for text, expected in (
            ("500 nghìn", {"max": 500_000, "maxOperator": "<="}),
            ("trên 500k", {"min": 500_000, "minOperator": ">"}),
            ("tầm 1,2 triệu", {"target": 1_200_000}),
            ("khoảng 1triệu VNĐ", {"target": 1_000_000}),
            ("từ 500k đến 800k", {"min": 500_000, "minOperator": ">=", "max": 800_000, "maxOperator": "<="}),
        ):
            self.assertEqual(price_limits(fold(text)), expected)
        for variant, price in zip(self.catalog["variants"], (499_000, 500_000, 800_000), strict=True):
            variant["price"] = price
        self.propose("product")
        outcomes = {
            "dưới 500k": [499_000], "trên 500k": [800_000], "tối đa 500k": [499_000, 500_000],
            "ít nhất 500k": [500_000, 800_000], "tầm 1 triệu": [800_000, 500_000, 499_000],
            "từ 500k đến 800k": [500_000, 800_000],
        }
        for amount, prices in outcomes.items():
            result = chat(f"Tìm bình {amount}")
            self.assertEqual([row["price"] for row in result["products"]], prices, amount)
        first = chat("Tìm bình đỏ dưới 500k")
        green = next(row for row in self.catalog["values"] if row["id"] == "green")
        self.catalog["variants"][2]["price"] = 480_000
        self.feng.execute_read.side_effect = None
        self.feng.execute_read.return_value = ([], [green["domainEntityId"]], None, None)
        self.propose("product", "feng_shui", continuation=True, action="replace_slot")
        palette = chat("Đổi sang bình hợp mệnh Mộc", conversation=first["conversationState"])
        self.assertEqual([row["variantId"] for row in palette["products"]], ["green-vase"])
        self.assertEqual(palette["conversationState"]["search"]["price"]["max"], 500_000)
        self.propose("product", continuation=True, action="replace_slot")
        target = chat("Nâng lên tầm 1 triệu", conversation=palette["conversationState"])
        self.assertEqual(target["conversationState"]["search"]["price"], {"target": 1_000_000})
        self.assertEqual([row["variantId"] for row in target["products"]], ["green-vase"])
        removed = chat("Giá bao nhiêu cũng được", conversation=target["conversationState"])
        self.assertEqual(removed["conversationState"]["search"]["price"], {})
        self.assertEqual([row["variantId"] for row in removed["products"]], ["green-vase"])
        self.propose("product", continuation=True, action="remove_slot")
        self.classify.return_value["updateFields"] = ["price"]
        equivalent = chat("Ngân sách không giới hạn nữa", conversation=target["conversationState"])
        self.assertEqual(equivalent["conversationState"]["search"]["price"], {})
        self.assertEqual([row["variantId"] for row in equivalent["products"]], ["green-vase"])
        self.propose("product", continuation=True, action="replace_slot")
        red = chat("Chọn màu đỏ đi", conversation=removed["conversationState"])
        self.assertEqual([row["variantId"] for row in red["products"]], ["red-vase"])
        any_color = chat("Màu nào cũng được, vẫn dưới 500k", conversation=first["conversationState"])
        self.assertEqual(any_color["conversationState"]["search"]["filters"], [])
        self.assertEqual(any_color["conversationState"]["search"]["price"]["max"], 500_000)
        shown = first["conversationState"]["displayed"][0]
        _, reference = plan_turn("Món đầu tiên dùng và bảo quản thế nào?", first["conversationState"])
        self.assertEqual(reference, {"target": shown, "purpose": "care"})
        for initial_price in (499_000, 550_000):
            self.catalog["variants"][0]["price"] = initial_price
            result = chat("Nếu dưới 500k không có thì xem món đắt hơn", conversation=first["conversationState"])
            self.assertEqual([row["price"] for row in result["products"]], [initial_price])
            self.assertEqual("mức giá ban đầu" in result["answer"], initial_price > 500_000)
            self.assertEqual(result["conversationState"]["search"]["price"]["max"], 500_000)

    def test_target_price_band_is_symmetric_and_respects_bounds(self):
        from app.catalog_retrieval import outside_target_band
        from app.query_analysis import fold, price_limits

        self.assertEqual([outside_target_band(n, 1_000_000) for n in (799_999, 800_000, 1_200_000, 1_200_001)],
                         [True, False, False, True])
        expected = {"target": 1_000_000, "max": 1_000_000, "maxOperator": "<="}
        for phrase in ("tầm 1 triệu nhưng tối đa 1 triệu", "tối đa 1 triệu, tầm 1 triệu"):
            self.assertEqual(price_limits(fold(phrase)), expected)
        self.assertEqual(price_limits(fold("khoảng 1 triệu, từ 800k đến 1,2 triệu")),
                         {"target": 1_000_000, "min": 800_000, "minOperator": ">=",
                          "max": 1_200_000, "maxOperator": "<="})
        self.propose("product")
        for prices, expected_prices, note in (
            ((900_000, 1_050_000, 1_300_000), [1_050_000, 900_000, 1_300_000], None),
            ((800_000, 1_200_000, 1_210_000), [800_000, 1_200_000, 1_210_000], None),
            ((600_000, 790_000, 1_500_000), [790_000, 600_000, 1_500_000], "thấp hơn 210.000"),
            ((600_000, 1_210_000, 1_500_000), [1_210_000, 600_000, 1_500_000], "cao hơn 210.000"),
        ):
            with self.subTest(prices=prices):
                for row, price in zip(self.catalog["variants"], prices, strict=True):
                    row["price"] = price
                result = chat("Tìm bình tầm 1 triệu")
                self.assertEqual([row["price"] for row in result["products"]], expected_prices)
                if note:
                    self.assertIn(note, result["answer"])
                else:
                    self.assertNotIn("vùng ưu tiên", result["answer"])
        self.catalog["variants"][0]["price"] = 1_000_000
        capped = chat("Tìm bình tầm 1 triệu nhưng tối đa 1 triệu")
        self.assertEqual([row["price"] for row in capped["products"]], [1_000_000])

    def test_removed_feng_color_stays_off_until_explicitly_selected(self):
        green = next(row for row in self.catalog["values"] if row["id"] == "green")
        self.catalog["types"].append({"id": "style", "code": "STYLE", "scope": "PRODUCT",
                                      "cardinality": "MULTIPLE", "displayName": "Phong cách"})
        self.catalog["values"].append({
            "id": "minimal", "code": "MINIMAL", "displayName": "Tối giản", "aliases": [],
            "attributeTypeId": "style", "isActive": True, "domainEntityId": None, "domainKgVersion": None,
        })
        self.catalog["product_assignments"].append({
            "ownerId": "vase", "attributeValueId": "minimal", "attributeTypeId": "style",
        })
        self.feng.execute_read.side_effect = None
        self.feng.execute_read.return_value = ([], [green["domainEntityId"]], None, None)
        self.propose("product", "feng_shui", "selection")
        first = chat("Tìm quà tặng sếp mệnh Mộc, tầm 1 triệu")
        self.assertEqual(first["products"][0]["variantId"], "green-vase")
        self.propose("product", "feng_shui", continuation=True, action="remove_slot")
        removed = chat("Không cần màu hợp mệnh nữa, chọn kiểu tối giản là được",
                       conversation=first["conversationState"])
        state = removed["conversationState"]
        self.assertFalse(state["search"]["fengColor"])
        self.assertEqual(state["fengSubject"], "mệnh Mộc")
        self.assertEqual(state["search"]["price"], {"target": 1_000_000})
        self.assertEqual([row["code"] for row in state["search"]["filters"]], ["MINIMAL"])
        # Keep the provider's old intent in the mock to verify the code enforces the stored choice.
        self.propose("product", "feng_shui", continuation=True, action="replace_slot")
        changed = chat("Nâng lên tầm 1,2 triệu", conversation=state)
        self.assertFalse(changed["conversationState"]["search"]["fengColor"])
        self.assertEqual(changed["conversationState"]["search"]["price"], {"target": 1_200_000})
        self.assertEqual(self.feng.execute_read.call_count, 1)
        red = chat("Chọn màu đỏ đi", conversation=changed["conversationState"])
        self.assertEqual([row["variantId"] for row in red["products"]], ["red-vase"])
        restored = chat("Ưu tiên lại màu hợp mệnh", conversation=red["conversationState"])
        self.assertEqual([row["variantId"] for row in restored["products"]], ["green-vase"])
        self.assertTrue(restored["conversationState"]["search"]["fengColor"])
        self.assertEqual([row["code"] for row in restored["conversationState"]["search"]["filters"]], ["MINIMAL"])
        capped = chat("Tầm 1 triệu nhưng tối đa 1 triệu", conversation=restored["conversationState"])
        self.assertEqual(capped["conversationState"]["search"]["price"],
                         {"target": 1_000_000, "max": 1_000_000, "maxOperator": "<="})
        any_price = chat("Giá bao nhiêu cũng được", conversation=capped["conversationState"])
        self.assertEqual(any_price["conversationState"]["search"]["price"], {})
        forgotten = chat("Bỏ phong thủy", conversation=any_price["conversationState"])
        self.assertNotIn("fengSubject", forgotten["conversationState"])
        self.assertFalse(forgotten["conversationState"]["search"]["fengColor"])

    def test_budget_relaxation_never_retries_on_incomplete_business_data(self):
        from pipelines.commerce import BusinessDataError

        self.propose("product")
        first = chat("Tìm bình đỏ dưới 500k")
        turn = "Nếu dưới 500k không có thì xem món đắt hơn"
        state = first["conversationState"]
        failures = (
            ("app.question.catalog_snapshot", BusinessDataError("Catalog unavailable")),
            ("pipelines.commerce.inventory", TimeoutError("Order timeout")),
            ("pipelines.commerce.inventory", None),
        )
        for path, error in failures:
            with self.subTest(path=path, error=error), patch(path, side_effect=error, return_value={}) as fetch:
                result = chat(turn, conversation=state)
                self.assertEqual(result["products"], [])
                self.assertIn("chưa kiểm tra được", result["answer"])
                self.assertNotIn("mức giá ban đầu", result["answer"])
                self.assertEqual(result["conversationState"], state)
                fetch.assert_called_once()

    def test_ocean_blue_uses_catalog_color_in_search_and_pending_reply(self):
        blue = next(row for row in self.catalog["values"] if row["id"] == "blue")
        blue.update(code="OCEAN_BLUE", displayName="Xanh nước biển", aliases=[])
        self.propose("product")
        first = chat(normalize("NFD", "tìm sản phẩm màu xanh dương đi"))
        self.assertEqual(first["status"], "ok")
        self.assertEqual([item["variantId"] for item in first["products"]], ["blue-vase"])
        self.assertEqual(first["conversationState"]["search"]["filters"][0]["code"], "OCEAN_BLUE")

        pending = {"pending": {"intents": ["product"], "question": "Tìm sản phẩm màu xanh dương đi",
                               "reasons": ["Bạn muốn màu hoặc loại men cụ thể nào?"]}}
        self.propose("out_of_scope")
        reply = chat(normalize("NFD", "màu xanh dương"), conversation=pending)
        self.assertEqual(reply["status"], "ok")
        self.assertEqual([item["variantId"] for item in reply["products"]], ["blue-vase"])
        self.assertNotIn("pending", reply["conversationState"])

        blue["isActive"] = False
        missing = chat("Màu xanh dương", conversation=pending)
        self.assertEqual(missing["products"], [])
        self.assertEqual(missing["clarification"], [
            "Danh mục hiện chưa có bộ lọc cho màu bạn nêu. Bạn có muốn xem màu khác không?",
        ])

    def test_year_only_and_exact_date_keep_birth_and_budget(self):
        domain = self.release[0]
        entities = {node["properties"]["name"]: key for key, node in domain.entities.items()}
        chunks = self.release[3]
        chunk = next(key for key, row in chunks.items() if "1935, 1995 | Sơn Đầu Hỏa" in row["text"])

        def claims(_tx, _version, *, subjects=(), predicates=(), year=None, **_options):
            predicate = predicates[0]
            if predicate == "HAS_REFERENCE_YEARS":
                self.assertIn(year, (1994, 1995))
                names = ("Ất Hợi" if year == 1995 else "Giáp Tuất", None)
            elif predicate == "HAS_NAP_AM":
                name = next(name for name in ("Ất Hợi", "Giáp Tuất") if entities[name] in subjects)
                names = (name, "Sơn Đầu Hỏa")
            elif predicate == "HAS_ELEMENT":
                names = ("Sơn Đầu Hỏa", "Hỏa")
            elif predicate == "HAS_COLOR_CORRESPONDENCE":
                names = ("Hỏa", "Đỏ")
            else:
                return []
            return [{"claimId": predicate, "predicate": predicate, "subjectId": entities[names[0]],
                     "objectId": entities[names[1]] if names[1] else None, "polarity": "positive",
                     "chunkId": chunk, "statement": "Bảng đối chiếu Can Chi, Nạp Âm và hành.",
                     "scope": "fixture", "conditions": [], "locators": []}]

        self.graph.side_effect = claims
        self.propose("feng_shui")
        first = chat("Sinh năm 1995 mệnh gì, hợp màu gì?")
        self.assertEqual(first["status"], "ok")
        self.assertIn("Tạm tính từ Tết âm lịch", first["answer"])
        self.assertEqual(first["conversationState"]["birth"], {"birthYear": 1995})
        self.propose("feng_shui", "product", continuation=True, action="add_information")
        second = chat("Gợi ý cho tôi bình hợp mệnh đó dưới 1 triệu", conversation=first["conversationState"])
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["conversationState"]["search"]["price"]["max"], 1_000_000)
        self.assertEqual(second["conversationState"]["birth"], {"birthYear": 1995})
        self.assertEqual([p["variantId"] for p in second["products"]], ["red-vase"])
        exact = chat("Ngày 20 tháng 1.", conversation=second["conversationState"])
        self.assertEqual(exact["status"], "ok")
        self.assertEqual(exact["conversationState"]["birth"]["birthDate"], "1995-01-20")
        self.assertEqual(exact["conversationState"]["search"]["price"]["max"], 1_000_000)
        self.assertNotIn("Tạm tính từ Tết âm lịch", exact["answer"])
        self.assertEqual([call.kwargs["year"] for call in self.graph.call_args_list if "year" in call.kwargs],
                         [1995, 1995, 1994])
        self.assertEqual(self.classify.call_count, 2)
        with patch.object(self.feng, "execute_read", return_value=(
            [], [], {"assumption": "Tạm tính từ Tết âm lịch."}, "conflicting_or_missing_birth_evidence"
        )):
            pending = chat("Gợi ý cho tôi bình hợp mệnh đó dưới 1 triệu", conversation=first["conversationState"])
        saved = pending["conversationState"]
        self.assertEqual(saved["pending"]["missingSlots"], ["birthDay", "birthMonth"])
        self.assertEqual(saved["search"]["price"]["max"], 1_000_000)
        self.assertIn("dưới 1 triệu", saved["pending"]["question"])

    def test_gifts_keep_explicit_element_and_cards_scope_missing_evidence(self):
        domain = self.release[0]
        elements = {node["properties"]["name"]: key for key, node in domain.entities.items()
                    if node["properties"]["domainType"] in {"Element", "Color"}}
        for element, color, variant in (("Mộc", "Xanh lá cây", "green-vase"), ("Hỏa", "Đỏ", "red-vase")):
            with self.subTest(element=element):
                self.graph.return_value = []
                self.feng.execute_read.side_effect = None
                self.feng.execute_read.return_value = ([], [elements[color]], None, None)
                self.propose("feng_shui", "selection", "product")
                result = chat(f"Sếp tôi mệnh {element}, nên tặng quà gì?")
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["conversationState"]["fengSubject"], f"mệnh {element}")
                self.assertTrue(result["conversationState"]["search"]["giftAdvice"])
                self.assertEqual(result["clarification"], [])
                self.assertEqual([p["variantId"] for p in result["products"]], [variant])
                context = {"analysis": {"intents": ["product", "selection", "care"]}}
                answer, _ = render(context, result["products"], [], evidence_bank(context, result["products"]))
                self.assertIn("dẫn chứng cho phần cách sử dụng hoặc bảo quản", answer)
                self.assertNotIn("lựa chọn theo nhu cầu", answer)
        ambiguous = chat("Sếp tôi mệnh Mộc/Hỏa, nên tặng quà gì?")
        self.assertEqual(ambiguous["status"], "needs_clarification")
        self.assertIn("tra theo mệnh", ambiguous["clarification"][0])

    def test_unresolved_reference_returns_before_intent_provider(self):
        result = chat("Mẫu đó còn hàng không?")
        self.assertEqual(result["status"], "needs_clarification")
        self.assertEqual(result["conversationState"]["pending"]["missingSlots"], ["reference"])
        self.classify.assert_not_called()

    def test_cod_and_cleaning_keep_their_sources(self):
        self.propose("policy", policy=["PAYMENT"])
        self.policy.return_value = ([{"policyCode": "PAYMENT", "publishedAt": "2026-01-01", "chunkId": "pay",
                                      "headingPath": ["Thanh toán"], "url": "/policies/PAYMENT",
                                      "text": "Cửa hàng chấp nhận thanh toán COD khi nhận hàng."}], [], "ok")
        cod = chat("Cửa hàng có hỗ trợ thanh toán COD không?")
        self.assertEqual(cod["status"], "ok")
        self.assertEqual(cod["citations"][0]["policyCode"], "PAYMENT")
        self.propose("care")
        cleaning = chat("Cách làm sạch vết ố trên bình gốm?")
        self.assertEqual(cleaning["status"], "ok")
        self.assertEqual(cleaning["conversationState"]["intents"], ["care"])
        self.assertEqual(cleaning["citations"][0]["type"], "knowledge")
