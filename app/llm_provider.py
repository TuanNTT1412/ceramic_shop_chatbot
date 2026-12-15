"""Provider and model configuration for intent and generation."""

import os

from pipelines.database_config import load_database_env

from . import openai_responses
from .openai_responses import ProviderError

GENERATION_MODELS = {
    "gpt-6-luna": "GPT-6 Luna",
    "gpt-5.6-luna": "GPT-5.6 Luna",
    "gpt-4.1-mini": "GPT-4.1 mini",
}
DEFAULT_MODEL = "gpt-6-luna"


def provider():
    load_database_env()
    if os.environ.get("CHAT_LLM_PROVIDER", "openai").strip().lower() != "openai":
        raise ProviderError("invalid_provider")
    return "openai"


def configured_int(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = minimum - 1
    if not minimum <= value <= maximum:
        raise ProviderError("invalid_configuration")
    return value


def intent_model():
    provider()
    model = os.environ.get("OPENAI_INTENT_MODEL", DEFAULT_MODEL).strip()
    if not openai_responses.valid_model(model):
        raise ProviderError("invalid_configuration")
    return model


def default_generation_model():
    provider()
    model = os.environ.get("OPENAI_GENERATION_MODEL", DEFAULT_MODEL).strip()
    if model not in GENERATION_MODELS:
        raise ProviderError("invalid_configuration")
    return model


def allowed_generation_models():
    default_generation_model()
    return GENERATION_MODELS


def generation_models():
    default = default_generation_model()
    openai_responses.api_key()
    intent_model()
    return [{"id": model, "name": name, "enabled": True, "provider": "OpenAI", "default": model == default}
            for model, name in GENERATION_MODELS.items()]


def complete(model, messages, *, timeout, max_tokens, schema):
    provider()
    return openai_responses.complete(model, messages, timeout=timeout, max_tokens=max_tokens, schema=schema)
