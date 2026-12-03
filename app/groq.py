"""Groq Chat Completions using strict JSON Schema."""

import json
import os
from urllib.request import Request

from .openrouter import OpenRouterError as ProviderError, http_error, receive, retry_after

BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
MODELS = {DEFAULT_MODEL: "GPT-OSS 120B", "openai/gpt-oss-20b": "GPT-OSS 20B"}


def config():
    base = os.environ.get("GROQ_BASE_URL", BASE_URL).strip().rstrip("/")
    if base != BASE_URL:
        raise ProviderError("invalid_provider")
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        raise ProviderError("not_configured")
    return base, key


def classify_error(status, headers=None, error=None):
    code = error.get("code") if isinstance(error, dict) else None
    if status == 413 or code in ("context_length_exceeded", "max_tokens_exceeded"):
        reason = "input_too_large"
    elif status == 503:
        reason = "provider_busy"
    elif status == 504:
        reason = "timeout"
    else:
        return http_error(status, headers, error)
    return ProviderError(reason, retry_after(headers), status=status)


def complete(model, messages, *, timeout, max_tokens, schema):
    base, key = config()
    if model not in MODELS:
        raise ProviderError("model_unavailable")
    name, contract = schema
    payload = {
        "model": model, "messages": messages, "stream": False,
        "max_completion_tokens": max_tokens, "reasoning_effort": "low",
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": name, "schema": contract, "strict": True}},
    }
    request = Request(base + "/chat/completions", data=json.dumps(payload).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    return receive(request, timeout, classify_error=classify_error)
