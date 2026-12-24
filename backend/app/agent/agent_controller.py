import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Send

from app.agent.loop import run_agent_turn
from app.agent.usage_cap import daily_cap, limit_reached_message
from app.dependencies import is_allowed_origin, run_service, workspace_service
from app.registry import registry

# backend/app — the agent loop loads prompt.md and skills/ relative to this.
APP_DIR = Path(__file__).resolve().parents[1]

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

MAX_MESSAGES = 200
MAX_MESSAGE_CHARS = 100_000
# The browser sends the whole chat each time; only the newest part of it goes to the model.
MAX_CHAT_BODY_BYTES = 2_000_000
# Request size, for cost: the daily cap counts requests, so without these one request could
# carry megabytes and cost dollars (red team 2026-12). Characters are not tokens: plain text
# is ~4 characters a token, adversarial text can be ~1, so the limits are set for the worst case.
# The newest message (what the user just typed) may be at most this long:
MAX_PROMPT_CHARS = 20_000
# Older messages are sent only while the newest ones fit in this many characters in total:
MAX_HISTORY_CHARS = 40_000

# How long closing a disconnected chat may wait for its running tool to stop.
_CLOSE_TIMEOUT_S = 10.0


def require_trusted_caller(request: Request) -> None:
    """Block drive-by requests: a web page the user visits must not be able to drive the agent.

    Requiring a JSON content type forces browsers to send a CORS preflight, which other
    origins fail; the Origin check also stops requests that skip the preflight.
    """
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")
    origin = request.headers.get("origin")
    if not is_allowed_origin(request):
        raise HTTPException(403, f"Origin not allowed: {origin}")


router = APIRouter(prefix="/api/agent", tags=["agent"], dependencies=[Depends(require_trusted_caller)])


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: Annotated[str, Field(max_length=MAX_MESSAGE_CHARS)]


class ChatRequest(BaseModel):
    """The provider and the model are the server's settings (AGENT_PROVIDER, AGENT_MODEL): the
    caps on requests and steps are set for them. A request that names one is refused, rather
    than answered by another model than it asked for."""

    model_config = ConfigDict(extra="forbid")
    messages: Annotated[list[ChatMessage], Field(min_length=1, max_length=MAX_MESSAGES)]


async def chat_request(request: Request) -> ChatRequest:
    """The request body, read and checked in one step.

    With a `req: ChatRequest` parameter FastAPI turns the JSON into Python objects first (up to 25
    times its size) and keeps them while it does other work, so those of many requests add up.
    """
    try:
        body = await request.body()
    except ClientDisconnect:
        raise HTTPException(400, "The request ended early") from None
    try:
        return ChatRequest.model_validate_json(body)
    except ValidationError as exc:
        detail = exc.errors(include_url=False, include_context=False, include_input=False)
        raise HTTPException(422, detail=detail) from None


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event)}\n\n"


def fit_history(messages: list[ChatMessage], budget: int = MAX_HISTORY_CHARS) -> list[ChatMessage]:
    """The newest messages whose text fits in budget, starting with a user message.

    The newest message is always kept; agent_chat refuses one over MAX_PROMPT_CHARS.
    """
    kept: list[ChatMessage] = []
    total = 0
    for message in reversed(messages):
        total += len(message.content)
        if kept and total > budget:
            break
        kept.append(message)
    kept.reverse()
    while len(kept) > 1 and kept[0].role != "user":
        kept.pop(0)
    return kept


async def _agent_events(req: ChatRequest) -> AsyncIterator[str]:
    """Run one agent turn and encode each event as a server-sent event line."""
    turn = run_agent_turn(
        [m.model_dump() for m in fit_history(req.messages)],
        registry=registry,
        run_service=run_service,
        workspace_service=workspace_service,
        app_dir=APP_DIR,
    )
    try:
        # aclosing: closing this stream closes the agent turn now, which cancels a running tool.
        async with aclosing(turn):
            async for event in turn:
                yield _sse(event)
    except Exception as exc:  # noqa: BLE001 - the HTTP response has already started; report the error in the stream
        yield _sse({"type": "error", "error": str(exc) or type(exc).__name__})


class _ClosingStreamingResponse(StreamingResponse):
    """StreamingResponse that always closes its body generator when the response ends.

    On a client disconnect Starlette cancels the response, but if the generator was paused at a
    yield (waiting for the send) it is only closed whenever it is garbage-collected. Closing it here
    runs the agent's cleanup (cancelling a running tool) right away.
    """

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                # Shielded so the disconnect's cancellation cannot interrupt the cleanup; bounded so a
                # stuck cleanup cannot hold the request open.
                with anyio.move_on_after(_CLOSE_TIMEOUT_S, shield=True):
                    await aclose()


async def _limit_reached_events() -> AsyncIterator[str]:
    yield _sse({"type": "error", "error": limit_reached_message()})


async def _error_events(message: str) -> AsyncIterator[str]:
    yield _sse({"type": "error", "error": message})


@router.post("/chat", max_body_size=MAX_CHAT_BODY_BYTES)
async def agent_chat(req: Annotated[ChatRequest, Depends(chat_request)]) -> StreamingResponse:
    newest = len(req.messages[-1].content)
    if newest > MAX_PROMPT_CHARS:
        # Checked before the daily cap, so a refused message does not use up a request.
        return StreamingResponse(
            _error_events(
                f"Your message is {newest:,} characters long; the limit is {MAX_PROMPT_CHARS:,}. "
                "Put long text in a workspace file and ask the agent to read it."
            ),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )
    if not daily_cap.try_acquire():
        # Answered as a normal event stream so the chat shows the reason instead of an HTTP error.
        return StreamingResponse(_limit_reached_events(), media_type="text/event-stream", headers=_SSE_HEADERS)
    return _ClosingStreamingResponse(
        _agent_events(req),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
