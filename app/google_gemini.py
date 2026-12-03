"""Google AI Studio text generation over the Gemini Developer API."""

import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .openrouter import NoRedirect, OpenRouterError as ProviderError

MODEL_ID = re.compile(r"gemini-[a-z0-9][a-z0-9.-]{0,112}")
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/"


def api_key():
    key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if not key:
        raise ProviderError("not_configured")
    return key


def error_reason(error):
    try:
        body = json.loads(error.read(32000))["error"]
        code = body.get("status")
        details = {item.get("reason") for item in body.get("details", []) if isinstance(item, dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        code, details = None, set()
    if error.code == 429 or code == "RESOURCE_EXHAUSTED":
        return "rate_limited"
    if error.code in (408, 504) or code == "DEADLINE_EXCEEDED":
        return "timeout"
    if error.code == 404 or code == "NOT_FOUND":
        return "model_unavailable"
    if error.code == 401 or code == "UNAUTHENTICATED" or "API_KEY_INVALID" in details:
        return "authentication_failed"
    if error.code == 403:
        return "access_denied"
    return "provider_unavailable" if error.code >= 500 else "request_rejected"


def complete(model, messages, *, timeout, max_tokens, schema):
    if not MODEL_ID.fullmatch(model):
        raise ProviderError("model_unavailable")
    config = {"maxOutputTokens": max_tokens, "responseMimeType": "application/json",
              "responseJsonSchema": schema}
    system = [{"text": m["content"]} for m in messages if m["role"] == "system"]
    contents = [{"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]} for m in messages if m["role"] != "system"]
    body = {"contents": contents, "generationConfig": config}
    if system:
        body["systemInstruction"] = {"parts": system}
    request = Request(ENDPOINT + model + ":generateContent", data=json.dumps(body).encode(),
                      headers={"x-goog-api-key": api_key(), "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            result = json.loads(response.read(256000))
    except HTTPError as exc:
        with exc:
            reason = error_reason(exc)
        raise ProviderError(reason, status=exc.code) from None
    except (TimeoutError, URLError) as exc:
        reason = "timeout" if isinstance(getattr(exc, "reason", exc), TimeoutError) else "provider_unavailable"
        raise ProviderError(reason) from None
    except OSError:
        raise ProviderError("provider_unavailable") from None
    except ValueError:
        raise ProviderError("invalid_response") from None
    try:
        if result.get("promptFeedback", {}).get("blockReason"):
            raise ProviderError("request_rejected")
        candidate = result["candidates"][0]
        if candidate.get("finishReason") == "MAX_TOKENS":
            raise ProviderError("output_truncated")
        if candidate.get("finishReason") not in (None, "STOP"):
            raise ProviderError("request_rejected")
        text = "".join(part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought"))
    except (TypeError, KeyError, AttributeError, IndexError):
        raise ProviderError("invalid_response") from None
    if not text.strip():
        raise ProviderError("empty_response")
    return text
