import io
import json
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from fastapi.testclient import TestClient

from app import intent_llm, openai_responses
from app.answer import SCHEMA as ANSWER_SCHEMA
from app.api import app
from app.chat import generate


FAKE_KEY = "fixture-only-api-key"
MODEL = "gpt-4.1-mini"
INTENT = {"intents": ["policy"], "mentions": ["COD"], "concepts": [], "policyCodes": ["PAYMENT"],
          "needsClarification": False, "continuation": False, "action": "new_task",
          "resolvedQuestion": "", "missingInformation": ""}
QUOTE = "Cửa hàng có hỗ trợ thanh toán COD khi nhận hàng."


def completed(value):
    return {"status": "completed", "output": [{"type": "reasoning"}, {
        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": json.dumps(value)}],
    }]}


class OpenAIResponsesTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "CHAT_LLM_PROVIDER": "openai", "OPENAI_API_KEY": FAKE_KEY,
            "OPENAI_INTENT_MODEL": "gpt-6-luna", "OPENAI_GENERATION_MODEL": "gpt-6-luna",
            "CHATBOT_INTERNAL_SECRET": "synthetic-internal-secret-for-tests",
            "INTENT_MODE": "llm", "INTENT_TIMEOUT_SECONDS": "60", "GENERATION_TIMEOUT_SECONDS": "60",
        }, clear=True))
        for module in ("app.api", "app.llm_provider", "app.intent_llm", "app.question", "app.chat"):
            self.enterContext(patch(f"{module}.load_database_env"))
        self.open = self.enterContext(patch("app.openai_responses.build_opener")).return_value.open

    def test_models_and_chat_use_two_strict_responses_and_keep_citation_validation(self):
        intent_model = "gpt-5.6-luna"
        publication = {"policyCode": "PAYMENT", "publishedAt": "2026-01-01", "chunkId": "pay",
                       "headingPath": ["Thanh toán"], "url": "/policies/PAYMENT", "text": QUOTE}
        answer = {"points": [
            {"text": QUOTE, "supports": [{"id": "S1", "quote": QUOTE}]},
            {"text": "Unsupported", "supports": [{"id": "S404", "quote": QUOTE}]},
        ]}
        self.open.side_effect = [io.BytesIO(json.dumps(completed(value)).encode()) for value in (INTENT, answer)]
        headers = {"X-Chatbot-Secret": os.environ["CHATBOT_INTERNAL_SECRET"]}
        with (
            patch("app.question.current_release", return_value=(SimpleNamespace(entities={}, version="test"),)),
            patch("app.question.knowledge", return_value=([], {})),
            patch("app.question.policy_evidence", return_value=([publication], [], "ok")),
            patch.dict(os.environ, {"OPENAI_INTENT_MODEL": intent_model}),
            TestClient(app) as client,
        ):
            models = client.get("/internal/models", headers=headers)
            self.assertEqual(models.status_code, 200)
            self.assertEqual(models.json(), [
                {"id": "gpt-6-luna", "name": "GPT-6 Luna", "enabled": True, "provider": "OpenAI", "default": True},
                {"id": "gpt-5.6-luna", "name": "GPT-5.6 Luna", "enabled": True, "provider": "OpenAI", "default": False},
                {"id": MODEL, "name": "GPT-4.1 mini", "enabled": True, "provider": "OpenAI", "default": False},
            ])
            self.open.assert_not_called()
            reply = client.post("/internal/chat", headers=headers, json={
                "question": "Shop có hỗ trợ COD không?", "model": MODEL, "conversation": None,
            })
        self.assertEqual(reply.status_code, 200)
        result = reply.json()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["usedModel"], MODEL)
        self.assertEqual([row["id"] for row in result["citations"]], ["S1"])
        self.assertEqual(result["warnings"], ["unsupported_points_removed"])
        self.assertEqual(self.open.call_count, 2)
        for call, (name, schema, timeout) in zip(self.open.call_args_list, (
            ("question_intents", intent_llm.SCHEMA, 12), ("grounded_answer", ANSWER_SCHEMA, 20),
        ), strict=True):
            request = call.args[0]
            payload = json.loads(request.data)
            self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
            self.assertEqual(request.get_header("Authorization"), "Bearer " + FAKE_KEY)
            self.assertEqual(call.kwargs["timeout"], timeout)
            self.assertEqual(payload["model"], intent_model if name == "question_intents" else MODEL)
            self.assertIs(payload["store"], False)
            self.assertEqual(payload.get("reasoning"), {"effort": "none"} if name == "question_intents" else None)
            self.assertEqual(payload["text"]["format"], {
                "name": name, "type": "json_schema", "strict": True, "schema": schema,
            })

    def test_http_and_network_errors_are_safe_and_never_retried(self):
        for status, code, expected in (
            (401, "invalid_api_key", "authentication_failed"),
            (403, "insufficient_permissions", "access_denied"),
            (429, "insufficient_quota", "quota_exhausted"),
            (429, "credit_balance_exhausted", "quota_exhausted"),
            (429, "project_spend_limit_exceeded", "quota_exhausted"),
            (429, "rate_limit_exceeded", "rate_limited"),
            (404, "model_not_found", "model_unavailable"),
            (504, "request_timeout", "timeout"),
            (503, "server_is_overloaded", "provider_busy"),
            (502, "server_error", "provider_unavailable"),
            (None, None, "timeout"),
        ):
            with self.subTest(code=code, status=status):
                self.open.reset_mock()
                self.open.side_effect = (
                    HTTPError(openai_responses.ENDPOINT, status, "fixture error", {},
                              io.BytesIO(json.dumps({"error": {"code": code, "message": FAKE_KEY}}).encode()))
                    if status else URLError(TimeoutError())
                )
                with self.assertLogs("app.openai_responses", level="WARNING") as logs:
                    with self.assertRaisesRegex(openai_responses.ProviderError, f"^{expected}$"):
                        intent_llm.classify("COD?")
                self.assertIn(f"provider=openai model=gpt-6-luna stage=intent code={expected}", logs.output[0])
                self.assertNotIn(FAKE_KEY, logs.output[0])
                self.open.assert_called_once()

    def test_invalid_schema_in_both_stages_and_incomplete_generation(self):
        for operation, stage, response, reason in (
            (lambda: intent_llm.classify("COD?"), "intent", completed({"intents": ["policy"]}), "invalid_output"),
            (lambda: generate(MODEL, [], {}), "generation", completed({"points": [{"text": 1}]}), "invalid_output"),
            (lambda: generate(MODEL, [], {}), "generation",
             {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, "output_truncated"),
        ):
            with self.subTest(stage=stage, reason=reason):
                self.open.reset_mock()
                self.open.return_value = io.BytesIO(json.dumps(response).encode())
                with self.assertLogs("app.openai_responses", level="WARNING") as logs:
                    with self.assertRaisesRegex(openai_responses.ProviderError, f"^{reason}$"):
                        operation()
                self.assertIn(f"stage={stage} code={reason}", logs.output[0])
                self.open.assert_called_once()

    def test_removed_providers_and_legacy_models_never_reach_openai(self):
        headers = {"X-Chatbot-Secret": os.environ["CHATBOT_INTERNAL_SECRET"]}
        with TestClient(app) as client:
            for provider, model in (("google", "gemini-3.5-flash-lite"), ("groq", "openai/gpt-oss-20b"),
                                    ("openrouter", "legacy/model:free")):
                with self.subTest(provider=provider):
                    with patch.dict(os.environ, {"CHAT_LLM_PROVIDER": provider}):
                        models = client.get("/internal/models", headers=headers)
                        self.assertEqual(models.status_code, 503)
                        self.assertEqual(models.json(), {"detail": "invalid_provider"})
                    rejected = client.post("/internal/chat", headers=headers,
                                           json={"question": "COD?", "model": model, "conversation": {}})
                    self.assertEqual(rejected.status_code, 422)
                    self.assertEqual(rejected.json(), {"detail": "invalid_model"})
        self.open.assert_not_called()
