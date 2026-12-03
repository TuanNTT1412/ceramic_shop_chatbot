"""Internal FastAPI transport for the chatbot runtime."""

import asyncio
from contextlib import asynccontextmanager
from hmac import compare_digest
import os
from threading import BoundedSemaphore
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from pipelines.database_config import load_database_env

from .chat import chat, generation_models
from .llm_provider import ProviderError, allowed_generation_models
from .openrouter import configured_int

MAX_BODY = 128 * 1024


@asynccontextmanager
async def lifespan(app):
    load_database_env()
    secret = os.environ.get("CHATBOT_INTERNAL_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("CHATBOT_INTERNAL_SECRET must have at least 32 characters")
    app.state.secret = secret.encode()
    app.state.capacity = BoundedSemaphore(configured_int("CHATBOT_MAX_CONCURRENT", 2, 1, 8))
    app.state.timeout = configured_int("CHATBOT_PROCESS_TIMEOUT_SECONDS", 105, 5, 300)
    yield


def authenticate(request: Request, token: Annotated[str | None, Header(alias="X-Chatbot-Secret")] = None):
    if not token or not compare_digest(token.encode(), request.app.state.secret):
        raise HTTPException(401, "unauthorized_service")


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
              dependencies=[Depends(authenticate)])


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
    model: str
    conversation: dict | None = None


@app.get("/internal/health")
async def health():
    return {"status": "ok"}


@app.get("/internal/models")
def models():
    try:
        return generation_models()
    except ProviderError as exc:
        raise HTTPException(503, exc.reason) from None


@app.post("/internal/chat")
async def respond(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "json_required")
    payload = bytearray()
    async for chunk in request.stream():
        payload.extend(chunk)
        if len(payload) > MAX_BODY:
            raise HTTPException(413, "request_too_large")
    try:
        turn = Turn.model_validate_json(bytes(payload))
    except ValidationError:
        raise HTTPException(422, "invalid_chat_request") from None
    try:
        allowed = allowed_generation_models()
    except ProviderError as exc:
        raise HTTPException(503, exc.reason) from None
    if turn.model not in allowed:
        raise HTTPException(422, "invalid_model")
    capacity = request.app.state.capacity
    if not capacity.acquire(blocking=False):
        raise HTTPException(503, "chatbot_busy")
    task = asyncio.create_task(asyncio.to_thread(chat, turn.question, turn.model, turn.conversation))

    def finish(future):
        capacity.release()
        if not future.cancelled():
            future.exception()

    task.add_done_callback(finish)
    try:
        return await asyncio.wait_for(asyncio.shield(task), request.app.state.timeout)
    except TimeoutError:
        raise HTTPException(504, "chatbot_timeout") from None
    except Exception:
        raise HTTPException(502, "chatbot_runtime_error") from None


if __name__ == "__main__":
    import uvicorn

    load_database_env()
    uvicorn.run(app, host=os.environ.get("CHATBOT_HOST", "127.0.0.1"),
                port=configured_int("CHATBOT_PORT", 8019, 1, 65535), access_log=False)
