"""Small shared OpenRouter transport for inference without tools."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pipelines.database_config import load_database_env

DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
DEFAULT_INTENT_MODEL = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
# Listed as zero-cost, text-capable by OpenRouter Models API on 2026-12-03.
MODELS = (
    ("google/gemma-4-26b-a4b-it:free", "Gemma 4 26B A4B", True),
    (DEFAULT_MODEL, "Nemotron 3 Ultra 550B A55B", False),
    ("nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "Nemotron 3 Nano Omni 30B A3B", False),
    ("nvidia/nemotron-3.5-lightning:free", "Nemotron 3.5 Lightning", False),
    ("liquid/lfm-3-1.7b:free", "LFM 3 1.7B", True),
    ("baidu/ernie-5.5-flash-preview:free", "ERNIE 5.5 Flash Preview", True),
)
ALLOWED = {model: supports_schema for model, _, supports_schema in MODELS}
RETRYABLE = {"rate_limited", "timeout", "provider_unavailable"}


class OpenRouterError(RuntimeError):
    def __init__(self, reason, retry_after=None, *, status=None, limit_source=None, limit_reset=None):
        super().__init__(reason)
        self.reason, self.retry_after = reason, retry_after
        self.status, self.limit_source, self.limit_reset = status, limit_source, limit_reset

    @property
    def account_limited(self):
        return bool(self.limit_source and self.limit_source.startswith("openrouter_free_tier_"))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def configured_int(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = minimum - 1
    if not minimum <= value <= maximum:
        raise OpenRouterError("invalid_configuration")
    return value


def retry_after(headers):
    raw = headers.get("Retry-After") if headers else None
    if raw is None:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
            return max(0, (when - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None


def http_error(status, headers=None, error=None):
    reason = {429: "rate_limited", 408: "timeout", 404: "model_unavailable",
              402: "billing_rejected", 401: "authentication_failed", 403: "access_denied"}.get(status)
    body = error if isinstance(error, dict) else {}
    metadata = body.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    provider_headers = metadata.get("headers")
    provider_headers = provider_headers if isinstance(provider_headers, dict) else {}
    source = metadata.get("limit_source")
    message = body.get("message", "")
    if status == 429 and not isinstance(source, str) and isinstance(message, str):
        phrase = message.casefold()
        phrase += " " + str(provider_headers.get("X-RateLimit-Limit", "")).casefold()
        if "free-models-per-day" in phrase:
            source = "openrouter_free_tier_per_day"
        elif "free-models-per-min" in phrase:
            source = "openrouter_free_tier_per_minute"
        elif "upstream" in phrase:
            source = "upstream_provider_shared_pool"
    source = source if isinstance(source, str) and source.replace("_", "").isalnum() and len(source) <= 80 else None
    reset = headers.get("X-RateLimit-Reset") if headers else None
    if reset is None:
        reset = provider_headers.get("X-RateLimit-Reset")
    reset = reset if isinstance(reset, str) and reset.isdigit() and len(reset) <= 16 else None
    delay = retry_after(headers)
    if delay is None:
        delay = retry_after(provider_headers)
    return OpenRouterError(reason or ("provider_unavailable" if status >= 500 else "request_rejected"),
                           delay, status=status, limit_source=source, limit_reset=reset)


def complete(model, messages, *, timeout, max_tokens, temperature=None, schema=None, retries=0, reasoning=None):
    load_database_env()
    base = os.environ.get("OPENROUTER_API_BASE_URL",
                          os.environ.get("INTENT_API_BASE_URL", "https://openrouter.ai/api/v1")).rstrip("/")
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key or not model:
        raise OpenRouterError("not_configured")
    if base != "https://openrouter.ai/api/v1":
        raise OpenRouterError("invalid_provider")
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": False}
    if temperature is not None:
        payload["temperature"] = temperature
    if reasoning is not None:
        payload["reasoning"] = reasoning
    if schema is not None:
        name, contract = schema
        payload["response_format"] = {"type": "json_schema",
                                      "json_schema": {"name": name, "strict": True, "schema": contract}}
    request = Request(base + "/chat/completions", data=json.dumps(payload).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    for attempt in range(retries + 1):
        try:
            return receive(request, timeout)
        except OpenRouterError as exc:
            delay = exc.retry_after if exc.retry_after is not None else 1
            if attempt == retries or exc.account_limited or exc.reason not in RETRYABLE or delay > 3:
                raise
            sleep(delay)


def receive(request, timeout, *, classify_error=http_error):
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            result = json.loads(response.read(256_000))
    except HTTPError as exc:
        with exc:
            try:
                result = json.loads(exc.read(32_000))
            except (ValueError, OSError):
                result = {}
        error = classify_error(exc.code, exc.headers, result.get("error") if isinstance(result, dict) else None)
        raise error from None
    except TimeoutError as exc:
        raise OpenRouterError("timeout") from exc
    except URLError as exc:
        reason = "timeout" if isinstance(exc.reason, TimeoutError) else "provider_unavailable"
        raise OpenRouterError(reason) from exc
    except OSError as exc:
        raise OpenRouterError("provider_unavailable") from exc
    except (ValueError, TypeError) as exc:
        raise OpenRouterError("invalid_response") from exc
    try:
        error = result.get("error")
        if isinstance(error, dict):
            status = error.get("code")
            raise classify_error(status, error=error) if type(status) is int else OpenRouterError("provider_unavailable")
        choice = result["choices"][0]
        if choice.get("finish_reason") == "length":
            raise OpenRouterError("output_truncated")
        if choice.get("finish_reason") in {"error", "content_filter"}:
            raise OpenRouterError("request_rejected")
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise OpenRouterError("empty_response")
        return content
    except (AttributeError, KeyError, IndexError, TypeError) as exc:
        raise OpenRouterError("invalid_response") from exc


def generation_models():
    load_database_env()
    default = os.environ.get("GENERATION_MODEL", DEFAULT_MODEL)
    return [{"id": model, "name": name, "enabled": True, "provider": "OpenRouter", "default": model == default}
            for model, name, _ in MODELS]
