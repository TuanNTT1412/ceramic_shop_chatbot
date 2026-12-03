import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app.answer import render
from app.chat import chat
from app.conversation import birth_parts, fill_birth, plan_turn
from app.intent_llm import IntentUnavailable
from app.query_analysis import analyze_question
from app.question import build_context


DOMAIN = SimpleNamespace(entities={}, version="test")
CATALOG = {
    "types": [{"id": "color", "code": "COLOR", "scope": "VARIANT", "cardinality": "SINGLE",
               "displayName": "Màu sắc"}],
    "values": [{"id": "red", "code": "RED", "displayName": "Đỏ", "aliases": [],
                "attributeTypeId": "color", "isActive": True, "domainEntityId": None, "domainKgVersion": None}],
    "categories": [], "products": [], "variants": [],
}


class ChatRegressionTests(TestCase):
    def test_partial_birth_survives_reload_and_requires_only_year(self):
        with patch("app.question.current_release", return_value=(DOMAIN,)), \
             patch("app.question.classify", side_effect=IntentUnavailable("rate_limited")), \
             patch("app.question.postgres"), patch("app.question.read_catalog", return_value=CATALOG):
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
             patch("app.question.postgres") as postgres, patch("app.question.read_catalog", return_value=CATALOG), \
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
             patch("app.question.postgres"), patch("app.question.read_catalog", return_value=CATALOG), \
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
