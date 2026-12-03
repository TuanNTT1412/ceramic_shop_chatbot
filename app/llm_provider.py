"""Provider selection and model configuration shared by intent and generation."""

import os

from pipelines.database_config import load_database_env

from . import google_gemini, groq, openrouter
from .openrouter import OpenRouterError as ProviderError

GOOGLE_DEFAULT_INTENT = GOOGLE_DEFAULT_GENERATION = "gemini-3.5-flash-lite"


def provider():
    load_database_env()
    name = os.environ.get("CHAT_LLM_PROVIDER", "groq").strip().lower()
    if name not in {"groq", "google", "openrouter"}:
        raise ProviderError("invalid_provider")
    return name


def google_model(variable, default):
    model = os.environ.get(variable, default).strip()
    if not google_gemini.MODEL_ID.fullmatch(model):
        raise ProviderError("invalid_configuration")
    return model


def groq_model(variable):
    model = os.environ.get(variable, groq.DEFAULT_MODEL).strip()
    if model not in groq.MODELS:
        raise ProviderError("invalid_configuration")
    return model


def intent_model():
    active = provider()
    if active == "groq":
        return groq_model("GROQ_INTENT_MODEL")
    if active == "google":
        return google_model("GOOGLE_INTENT_MODEL", GOOGLE_DEFAULT_INTENT)
    return os.environ.get("INTENT_MODEL", openrouter.DEFAULT_INTENT_MODEL)


def default_generation_model():
    active = provider()
    if active == "groq":
        return groq_model("GROQ_GENERATION_MODEL")
    if active == "google":
        return google_model("GOOGLE_GENERATION_MODEL", GOOGLE_DEFAULT_GENERATION)
    model = os.environ.get("GENERATION_MODEL", openrouter.DEFAULT_MODEL)
    if model not in openrouter.ALLOWED:
        raise ProviderError("invalid_configuration")
    return model


def allowed_generation_models():
    if provider() != "openrouter":
        return {default_generation_model(): True}
    return openrouter.ALLOWED


def generation_models():
    active = provider()
    if active == "groq":
        groq.config()
        intent_model()
        model = default_generation_model()
        return [{"id": model, "name": groq.MODELS[model], "enabled": True, "provider": "Groq", "default": True}]
    if active == "google":
        google_gemini.api_key()
        intent_model()
        model = default_generation_model()
        return [{"id": model, "name": model.replace("gemini-", "Gemini ", 1).replace("-flash", " Flash").replace("-lite", "-Lite"),
                 "enabled": True, "provider": "Google", "default": True}]
    if not os.environ.get("OPENROUTER_API_KEY", "").strip():
        raise ProviderError("not_configured")
    default_generation_model()
    return openrouter.generation_models()


def complete(model, messages, *, timeout, max_tokens, temperature=None, schema=None, retries=0, reasoning=None):
    active = provider()
    if active == "groq":
        return groq.complete(model, messages, timeout=timeout, max_tokens=max_tokens, schema=schema)
    if active == "google":
        return google_gemini.complete(model, messages, timeout=timeout, max_tokens=max_tokens, schema=schema[1])
    return openrouter.complete(model, messages, timeout=timeout, max_tokens=max_tokens, temperature=temperature,
                               schema=schema, retries=retries, reasoning=reasoning)
