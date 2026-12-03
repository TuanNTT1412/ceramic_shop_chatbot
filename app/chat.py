"""Public chatbot entry point. The caller owns each conversation state."""

import os

from pipelines.database_config import load_database_env

from .answer import SCHEMA, evidence_bank, grounded_output, prompt_for, public_products, render
from .conversation import RESUME, TASK_KEYS, next_state, plan_turn, prior_state
from .llm_provider import (ProviderError, allowed_generation_models, complete, default_generation_model,
                           generation_models, provider)
from .openrouter import RETRYABLE, configured_int
from .question import build_context
from .query_analysis import fold

__all__ = ["chat", "generation_models"]
NOTICES = {
    "greeting": "Chào bạn! Mình có thể giúp tìm đồ gốm, hướng dẫn bảo quản hoặc tra chính sách của cửa hàng.",
    "out_of_scope": "Mình có thể hỗ trợ các câu hỏi về đồ gốm, sản phẩm và chính sách của Gốm sứ Hữu Nhật.",
    "unpublished_policy": "Chưa có chính sách công khai đã xác nhận. Bạn vui lòng liên hệ cửa hàng.",
    "no_matching_product": "Hiện chưa tìm thấy sản phẩm đáp ứng đủ các điều kiện bạn nêu.",
    "no_evidence": "Mình chưa có đủ dữ liệu để xác nhận. Bạn có thể mô tả rõ hơn nhu cầu của mình.",
}
MODEL_FAILURES = RETRYABLE | {"model_unavailable", "empty_response", "invalid_response",
                             "invalid_output", "output_truncated", "request_rejected"}


def generate(model, messages, permitted):
    timeout = configured_int("GENERATION_TIMEOUT_SECONDS", 20, 1, 60)
    tokens = configured_int("GENERATION_MAX_OUTPUT_TOKENS", 3000, 128, 4000)
    retries = configured_int("GENERATION_RETRIES", 1, 0, 2)
    allowed = allowed_generation_models()
    fallback = os.environ.get("GENERATION_FALLBACK_MODEL", "").strip() if provider() == "openrouter" else ""
    if fallback and fallback not in allowed:
        raise ProviderError("invalid_fallback_model")

    def invoke(selected):
        schema = ("grounded_answer", SCHEMA) if allowed[selected] else None
        reasoning = {"effort": "low", "exclude": True} if selected.startswith("nvidia/") else None
        return grounded_output(complete(selected, messages, timeout=timeout, max_tokens=tokens,
                                        temperature=0, schema=schema, retries=retries, reasoning=reasoning), permitted)

    try:
        ids, discarded = invoke(model)
    except ProviderError as exc:
        # A configured fallback is the only alternate. Honor a provider's explicit backoff.
        if (not fallback or fallback == model or exc.reason not in MODEL_FAILURES
                or exc.account_limited or (exc.retry_after is not None and exc.retry_after > 0)):
            raise
        try:
            ids, discarded = invoke(fallback)
        except ProviderError as fallback_exc:
            raise ProviderError(fallback_exc.reason) from exc
        return fallback, ids, discarded, exc.reason
    return model, ids, discarded, None


def chat(question, model=None, conversation=None):
    """Return answer, verified citations/products, and the updated state for this conversation."""
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 1500:
        raise ValueError("Question must contain 1–1500 characters")
    question = question.strip()
    load_database_env()
    state = prior_state(conversation)
    allowed = allowed_generation_models()
    previous_model = state.get("generationModel")
    selected = model if model is not None else (
        previous_model if isinstance(previous_model, str) and previous_model in allowed else default_generation_model())
    result = {"answer": "", "citations": [], "products": [], "requestedModel": selected if isinstance(selected, str) else None,
              "usedModel": None, "conversationState": state, "status": "invalid_model", "clarification": [], "warnings": []}
    if not isinstance(selected, str) or selected not in allowed:
        result["answer"] = "Model được chọn không nằm trong danh sách model được phép."
        return result

    history = configured_int("CHAT_HISTORY_TURNS", 6, 0, 12)
    original_state = state
    retrieval_question, plan = plan_turn(question, state)
    if RESUME.fullmatch(fold(question)) and state.get("previousTask", {}).get("purpose"):
        previous = state["previousTask"]
        state = {key: value for key, value in state.items() if key not in TASK_KEYS and key != "previousTask"}
        state.update(previous)
        state["previousTask"] = {key: original_state[key] for key in TASK_KEYS if key in original_state}
        if previous.get("pending"):
            plan = {"resumePending": True}
        else:
            retrieval_question = previous["purpose"]
            plan = {"intents": previous.get("intents", []), "inherit": previous.get("search")}
    try:
        context = build_context(retrieval_question, conversation={"turn": plan, "state": state})
    except ProviderError as exc:
        return result | provider_failure(exc)
    result["status"] = context["status"]
    result["products"] = public_products(context)
    if result["status"] == "needs_clarification":
        result["clarification"] = context["analysis"].get("clarificationReasons", [])
        result["answer"] = " ".join(result["clarification"]) or "Bạn có thể nói rõ hơn điều mình muốn tìm không?"
    elif result["status"] != "ok":
        result["answer"] = NOTICES.get(result["status"], NOTICES["no_evidence"])
    else:
        follows = context.get("continuation") and not context.get("newTopic")
        result.update(answer_from_context(question, context, state if follows else {}, result["products"], selected))
    result["conversationState"] = (original_state if result["status"] == "generation_unavailable"
                                   else next_state(state, question, context, result, history, plan))
    return result


def answer_from_context(question, context, state, products, selected):
    bank = evidence_bank(context, products)
    if not bank:
        return {"answer": NOTICES["no_evidence"], "status": "no_evidence"}
    budget = configured_int("CHAT_CONTEXT_CHARS", 4500, 3000, 24000)
    messages, permitted = prompt_for(question, context, state, bank, budget)
    if not permitted:
        return {"answer": NOTICES["no_evidence"], "status": "no_evidence", "warnings": ["context_limit"]}
    try:
        used, ids, discarded, fallback_reason = generate(selected, messages, permitted)
    except ProviderError as exc:
        return provider_failure(exc)
    answer, citations = render(context, products, ids, bank)
    warnings = ["unsupported_points_removed"] if discarded else []
    if fallback_reason:
        warnings.append(f"generation_fallback:{fallback_reason}")
    return {"answer": answer or NOTICES["no_evidence"], "citations": citations, "usedModel": used,
            "status": "ok" if citations else "no_evidence", "warnings": warnings}


def provider_failure(error):
    messages = {"rate_limited": "Model đang giới hạn lượt gọi. Bạn vui lòng thử lại sau.",
                "provider_busy": "Dịch vụ AI đang quá tải. Bạn vui lòng thử lại sau.",
                "input_too_large": "Nội dung vượt giới hạn của model. Bạn có thể thử câu hỏi ngắn hơn.",
                "output_truncated": "Câu trả lời vượt giới hạn của model. Bạn có thể thử câu hỏi hẹp hơn.",
                "model_unavailable": "Model được chọn hiện không khả dụng.",
                "not_configured": "Dịch vụ AI chưa được cấu hình.",
                "timeout": "Dịch vụ AI phản hồi quá lâu. Bạn có thể gửi lại."}
    return {"answer": messages.get(error.reason, "Dịch vụ AI chưa xử lý được yêu cầu. Bạn vui lòng thử lại sau."),
            "status": "generation_unavailable", "warnings": [error.reason]}
