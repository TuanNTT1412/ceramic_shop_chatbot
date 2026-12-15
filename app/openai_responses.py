"""Direct OpenAI Responses API transport for structured text."""

from http.client import HTTPException
import json
import logging
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ENDPOINT = "https://api.openai.com/v1/responses"
MODEL_ID = re.compile(r"(?:gpt|o[0-9]+)-[a-z0-9][a-z0-9.-]*")
MAX_RESPONSE_BYTES = 256_000
LOG = logging.getLogger(__name__)
QUOTA_CODES = {
    "insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached",
    "billing_not_active", "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded",
}


class ProviderError(RuntimeError):
    def __init__(self, reason, *, status=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid_model(model):
    return isinstance(model, str) and len(model) <= 120 and bool(MODEL_ID.fullmatch(model))


def api_key():
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ProviderError("not_configured")
    if not key.isascii() or any(char.isspace() or not char.isprintable() for char in key):
        raise ProviderError("invalid_configuration")
    return key


def log_failure(model, stage, error):
    LOG.warning("provider=openai model=%s stage=%s code=%s upstream_status=%s",
                model if valid_model(model) else "-", stage, error.reason, error.status)


def error_reason(error, status=None):
    if not isinstance(error, dict):
        error = {}
    codes = {error.get(key) for key in ("code", "type") if isinstance(error.get(key), str)}
    if codes & QUOTA_CODES or status == 402:
        return "quota_exhausted"
    if "invalid_api_key" in codes or status == 401:
        return "authentication_failed"
    if codes & {"model_not_found", "model_not_available", "unsupported_model"} or status == 404:
        return "model_unavailable"
    if status == 403:
        return "access_denied"
    if codes & {"rate_limit_exceeded", "rate_limit_error", "slow_down"} or status == 429:
        return "rate_limited"
    if codes & {"timeout", "request_timeout"} or status in (408, 504):
        return "timeout"
    if "context_length_exceeded" in codes:
        return "input_too_large"
    if "invalid_json_schema" in codes:
        return "invalid_configuration"
    if "server_is_overloaded" in codes:
        return "provider_busy"
    if status is None or status >= 500:
        return "provider_unavailable"
    return "request_rejected"


def response_text(result):
    try:
        status = result["status"]
        if status == "incomplete":
            reason = (result.get("incomplete_details") or {}).get("reason")
            raise ProviderError("output_truncated" if reason == "max_output_tokens" else "request_rejected")
        if status == "failed":
            raise ProviderError(error_reason(result.get("error") or {}))
        if status != "completed":
            raise ProviderError("invalid_response")
        parts = []
        for item in result["output"]:
            if item["type"] != "message" or item.get("role") != "assistant":
                continue
            for part in item["content"]:
                if part["type"] == "refusal":
                    raise ProviderError("request_rejected")
                if part["type"] == "output_text":
                    parts.append(part["text"])
        text = "".join(parts)
    except (KeyError, TypeError, AttributeError):
        raise ProviderError("invalid_response") from None
    if not text.strip():
        raise ProviderError("empty_response")
    return text


def complete(model, messages, *, timeout, max_tokens, schema):
    if not valid_model(model):
        raise ProviderError("model_unavailable")
    name, definition = schema
    body = {"model": model, "input": messages, "store": False, "max_output_tokens": max_tokens,
            "text": {"format": {"type": "json_schema", "name": name, "strict": True, "schema": definition}}}
    if model in {"gpt-6-luna", "gpt-5.6-luna"}:
        body["reasoning"] = {"effort": "none"}
    request = Request(ENDPOINT, data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + api_key(), "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ProviderError("invalid_response")
            result = json.loads(raw)
    except HTTPError as exc:
        with exc:
            try:
                error = json.loads(exc.read(32_000)).get("error")
            except (OSError, ValueError, AttributeError, HTTPException):
                error = None
        reason = error_reason(error, exc.code)
        raise ProviderError(reason, status=exc.code) from None
    except (TimeoutError, URLError) as exc:
        reason = "timeout" if isinstance(getattr(exc, "reason", exc), TimeoutError) else "provider_unavailable"
        raise ProviderError(reason) from None
    except (OSError, HTTPException):
        raise ProviderError("provider_unavailable") from None
    except ValueError:
        raise ProviderError("invalid_response") from None
    return response_text(result)
