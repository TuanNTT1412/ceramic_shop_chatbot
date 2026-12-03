import io
import json
import os
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from app import google_gemini, groq, llm_provider
from app.chat import chat, generate
from app.intent_llm import classify


class LlmProviderTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"CHAT_LLM_PROVIDER": "google", "GOOGLE_API_KEY": "test-key"}, clear=True)
        loader = patch("app.llm_provider.load_database_env")
        env.start()
        loader.start()
        self.addCleanup(env.stop)
        self.addCleanup(loader.stop)

    def test_google_defaults_to_one_generation_model(self):
        rows = llm_provider.generation_models()
        self.assertEqual([row["id"] for row in rows], [llm_provider.GOOGLE_DEFAULT_GENERATION])
        self.assertEqual(rows[0]["provider"], "Google")
        self.assertTrue(rows[0]["default"])
        os.environ["GOOGLE_INTENT_MODEL"] = "gemini-intent-test"
        self.assertNotIn(llm_provider.intent_model(), llm_provider.allowed_generation_models())
        os.environ["GOOGLE_API_KEY"] = ""
        with self.assertRaisesRegex(llm_provider.ProviderError, "^not_configured$"):
            llm_provider.generation_models()

    def test_openrouter_catalog_is_separate(self):
        os.environ.update(CHAT_LLM_PROVIDER="openrouter", OPENROUTER_API_KEY="test-openrouter")
        with patch("app.openrouter.load_database_env"):
            rows = llm_provider.generation_models()
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row["provider"] == "OpenRouter" for row in rows))
        self.assertNotIn(llm_provider.GOOGLE_DEFAULT_GENERATION, llm_provider.allowed_generation_models())

    def test_intent_and_generation_use_independent_configured_models(self):
        os.environ.update(GOOGLE_INTENT_MODEL="gemini-intent-test", GOOGLE_GENERATION_MODEL="gemini-generation-test")
        intent = {"intents": ["knowledge"], "mentions": [], "concepts": [], "policyCodes": [],
                  "needsClarification": False, "continuation": False, "resolvedQuestion": "",
                  "missingInformation": "", "action": "new_task"}
        with patch("app.intent_llm.load_database_env"), patch(
            "app.google_gemini.complete", side_effect=[json.dumps(intent), '{"points":[]}']
        ) as call:
            self.assertEqual(classify("Men là gì?"), intent)
            generate("gemini-generation-test", [], {})
        self.assertEqual([args.args[0] for args in call.call_args_list],
                         ["gemini-intent-test", "gemini-generation-test"])
        self.assertTrue(all("schema" in args.kwargs for args in call.call_args_list))

    def test_google_uses_json_schema_and_header(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "ignore"}, {"text": '{"ok":true}'}]}}]}).encode()
        schema = {"type": "object"}
        with patch("app.google_gemini.build_opener") as opener:
            opener.return_value.open.return_value = response
            result = google_gemini.complete("gemini-test", [{"role": "user", "content": "probe"}],
                                            timeout=2, max_tokens=100, schema=schema)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(result, '{"ok":true}')
        self.assertEqual(request.get_header("X-goog-api-key"), "test-key")
        self.assertNotIn("test-key", request.full_url)
        self.assertEqual(json.loads(request.data)["generationConfig"]["responseJsonSchema"], schema)

    def test_quota_invalid_key_model_and_timeout_are_classified(self):
        for status, details, reason in ((429, {}, "rate_limited"), (404, {}, "model_unavailable"),
                                        (400, {"details": [{"reason": "API_KEY_INVALID"}]}, "authentication_failed"),
                                        (503, {}, "provider_unavailable")):
            error = HTTPError("https://example.invalid", status, "", {}, io.BytesIO(json.dumps({"error": details}).encode()))
            with patch("app.google_gemini.build_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaisesRegex(llm_provider.ProviderError, f"^{reason}$"):
                    google_gemini.complete("gemini-test", [], timeout=2, max_tokens=100, schema={})
                opener.return_value.open.assert_called_once()
        with patch("app.google_gemini.build_opener") as opener:
            opener.return_value.open.side_effect = URLError(TimeoutError())
            with self.assertRaisesRegex(llm_provider.ProviderError, "^timeout$"):
                google_gemini.complete("gemini-test", [], timeout=2, max_tokens=100, schema={})

    def test_google_failure_keeps_state_and_does_not_switch_provider(self):
        os.environ["GENERATION_FALLBACK_MODEL"] = "nvidia/nemotron-3-ultra-550b-a55b:free"
        state = {"pending": {"question": "Tìm bình men ngọc"}}
        error = llm_provider.ProviderError("rate_limited")
        with patch("app.chat.load_database_env"), patch("app.chat.build_context", side_effect=error):
            response = chat("Mẫu nào còn hàng?", conversation=state)
        self.assertEqual(response["conversationState"], state)
        self.assertEqual(response["status"], "generation_unavailable")
        self.assertEqual(response["warnings"], ["rate_limited"])
        with patch("app.google_gemini.complete", side_effect=error), patch("app.openrouter.complete") as alternate:
            with self.assertRaisesRegex(llm_provider.ProviderError, "^rate_limited$"):
                generate(llm_provider.GOOGLE_DEFAULT_GENERATION, [], {})
        alternate.assert_not_called()


class GroqProviderTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"GROQ_API_KEY": "test-groq"}, clear=True)
        loader = patch("app.llm_provider.load_database_env")
        env.start()
        loader.start()
        self.addCleanup(env.stop)
        self.addCleanup(loader.stop)

    def test_default_provider_advertises_only_configured_generation_model(self):
        os.environ["GROQ_INTENT_MODEL"] = "openai/gpt-oss-20b"
        self.assertEqual(llm_provider.provider(), "groq")
        self.assertEqual(llm_provider.intent_model(), "openai/gpt-oss-20b")
        self.assertEqual(llm_provider.generation_models(), [
            {"id": groq.DEFAULT_MODEL, "name": "GPT-OSS 120B", "enabled": True, "provider": "Groq", "default": True}
        ])
        self.assertEqual(llm_provider.allowed_generation_models(), {groq.DEFAULT_MODEL: True})
        os.environ["GROQ_API_KEY"] = ""
        with self.assertRaisesRegex(llm_provider.ProviderError, "^not_configured$"):
            llm_provider.generation_models()

    def test_intent_and_generation_send_strict_schemas(self):
        intent = {"intents": ["knowledge"], "mentions": [], "concepts": [], "policyCodes": [],
                  "needsClarification": False, "continuation": False, "resolvedQuestion": "",
                  "missingInformation": "", "action": "new_task"}
        with patch("app.intent_llm.load_database_env"), patch("app.groq.receive", side_effect=[
            json.dumps(intent), '{"points":[]}'
        ]) as receive:
            self.assertEqual(classify("Men là gì?"), intent)
            self.assertEqual(generate(groq.DEFAULT_MODEL, [], {}), (groq.DEFAULT_MODEL, [], False, None))
        for call, name in zip(receive.call_args_list, ("question_intents", "grounded_answer"), strict=True):
            request = call.args[0]
            payload = json.loads(request.data)
            self.assertEqual(request.full_url, groq.BASE_URL + "/chat/completions")
            self.assertNotIn("test-groq", request.full_url)
            self.assertEqual(payload["model"], groq.DEFAULT_MODEL)
            self.assertGreater(payload["max_completion_tokens"], 0)
            self.assertTrue(payload["response_format"]["json_schema"]["strict"])
            self.assertEqual(payload["response_format"]["json_schema"]["name"], name)

    def test_provider_errors_are_classified_without_switching_provider(self):
        for status, code, reason in ((429, None, "rate_limited"), (503, None, "provider_busy"),
                                     (504, None, "timeout"), (413, None, "input_too_large"),
                                     (400, "context_length_exceeded", "input_too_large")):
            body = json.dumps({"error": {"code": code}}).encode()
            error = HTTPError(groq.BASE_URL, status, "", {}, io.BytesIO(body))
            with patch("app.openrouter.build_opener") as opener, patch("app.google_gemini.complete") as alternate:
                opener.return_value.open.side_effect = error
                with self.assertRaisesRegex(llm_provider.ProviderError, f"^{reason}$"):
                    generate(groq.DEFAULT_MODEL, [], {})
                opener.return_value.open.assert_called_once()
                alternate.assert_not_called()

    def test_truncated_output_is_never_parsed_as_partial_json(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"choices":[{"finish_reason":"length"}]}'
        with patch("app.openrouter.build_opener") as opener:
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(llm_provider.ProviderError, "^output_truncated$"):
                generate(groq.DEFAULT_MODEL, [], {})
