"""Public chatbot entry point. The caller owns each conversation state."""

import os

from pipelines.database_config import load_database_env

from .answer import SCHEMA, evidence_bank, grounded_output, prompt_for, public_products, render
from .conversation import next_state, plan_turn, prior_state
from .openrouter import (ALLOWED, DEFAULT_MODEL, RETRYABLE, OpenRouterError, complete, configured_int,
                         generation_models)
from .question import build_context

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
    fallback = os.environ.get("GENERATION_FALLBACK_MODEL", "").strip() or None
    if fallback and fallback not in ALLOWED:
        raise OpenRouterError("invalid_fallback_model")

    def invoke(selected):
        schema = ("grounded_answer", SCHEMA) if ALLOWED[selected] else None
        reasoning = {"effort": "low", "exclude": True} if selected.startswith("nvidia/") else None
        return grounded_output(complete(selected, messages, timeout=timeout, max_tokens=tokens,
                                        temperature=0, schema=schema, retries=retries, reasoning=reasoning), permitted)

    try:
        ids, discarded = invoke(model)
    except OpenRouterError as exc:
        # A configured fallback is the only alternate. Honor a provider's explicit backoff.
        if (not fallback or fallback == model or exc.reason not in MODEL_FAILURES
                or exc.account_limited or (exc.retry_after is not None and exc.retry_after > 0)):
            raise
        try:
            ids, discarded = invoke(fallback)
        except OpenRouterError as fallback_exc:
            raise OpenRouterError(fallback_exc.reason) from exc
        return fallback, ids, discarded, exc.reason
    return model, ids, discarded, None


def chat(question, model=None, conversation=None):
    """Return answer, verified citations/products, and the updated state for this conversation."""
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 1500:
        raise ValueError("Question must contain 1–1500 characters")
    question = question.strip()
    load_database_env()
    state = prior_state(conversation)
    selected = model if model is not None else state.get("generationModel", os.environ.get("GENERATION_MODEL", DEFAULT_MODEL))
    result = {"answer": "", "citations": [], "products": [], "requestedModel": selected if isinstance(selected, str) else None,
              "usedModel": None, "conversationState": state, "status": "invalid_model", "clarification": [], "warnings": []}
    if not isinstance(selected, str) or selected not in ALLOWED:
        result["answer"] = "Model được chọn không nằm trong danh sách model được phép."
        return result

    history = configured_int("CHAT_HISTORY_TURNS", 6, 0, 12)
    retrieval_question, plan = plan_turn(question, state)
    if plan.get("clarify"):
        context = {"status": "needs_clarification", "analysis": {"clarificationReasons": [plan["clarify"]]}}
    else:
        context = build_context(retrieval_question, conversation={"turn": plan} if plan and not plan.get("reset") else None)
    result["status"] = context["status"]
    result["products"] = public_products(context)
    if result["status"] == "needs_clarification":
        result["clarification"] = context["analysis"].get("clarificationReasons", [])
        result["answer"] = " ".join(result["clarification"]) or "Bạn có thể nói rõ hơn điều mình muốn tìm không?"
    elif result["status"] != "ok":
        result["answer"] = NOTICES.get(result["status"], NOTICES["no_evidence"])
    else:
        follows = bool(plan and not plan.get("reset")) or retrieval_question != question
        result.update(answer_from_context(question, context, state if follows else {}, result["products"], selected))
    result["conversationState"] = next_state(state, question, context, result, history, plan)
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
    except OpenRouterError as exc:
        if exc.reason == "rate_limited":
            message = "Model đang giới hạn lượt gọi. Bạn vui lòng thử lại sau."
        elif exc.reason == "model_unavailable":
            message = "Model được chọn hiện không khả dụng trên OpenRouter."
        else:
            message = "Hiện mình chưa thể tạo câu trả lời. Bạn vui lòng thử lại sau."
        return {"answer": message, "status": "generation_unavailable", "warnings": [exc.reason]}
    answer, citations = render(context, products, ids, bank)
    warnings = ["unsupported_points_removed"] if discarded else []
    if fallback_reason:
        warnings.append(f"generation_fallback:{fallback_reason}")
    return {"answer": answer or NOTICES["no_evidence"], "citations": citations, "usedModel": used,
            "status": "ok" if citations else "no_evidence", "warnings": warnings}
