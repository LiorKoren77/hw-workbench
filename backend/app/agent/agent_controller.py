import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Message, Send

from app.agent.loop import run_agent_turn
from app.agent.usage_cap import daily_cap, limit_reached_message
from app.dependencies import is_allowed_origin, run_service, workspace_service
from app.registry import registry

logger = logging.getLogger(__name__)

# backend/app — the agent loop loads prompt.md and skills/ relative to this.
APP_DIR = Path(__file__).resolve().parents[1]

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# What a request may hold, for memory. The browser sends the newest part of the chat each time, well
# within this (frontend/src/components/chat/history.ts); the model gets the newest part of that.
MAX_MESSAGES = 2000
MAX_CHAT_BODY_BYTES = 2_000_000
# Request size, for cost: the daily cap counts requests, so without these one request could
# carry megabytes and cost dollars (red team 2026-12). Characters are not tokens: plain text
# is ~4 characters a token, adversarial text can be ~1, so the limits are set for the worst case.
# The newest message (what the user just typed) may be at most this long:
MAX_PROMPT_CHARS = 20_000
# Older messages are sent only while the newest ones fit in this many characters in total, and at
# most this many messages:
MAX_HISTORY_CHARS = 40_000
MAX_HISTORY_MESSAGES = 200
# Of an older message over this, the start and the end are sent, so that one long answer does not
# take the place of all that was said before it:
MAX_OLD_MESSAGE_CHARS = 10_000
_MIDDLE_LEFT_OUT = "\n[... the server left out the middle of this long message ...]\n"
# In place of a user's message that was refused when it was new (over MAX_PROMPT_CHARS); the
# browser keeps it in the chat.
_REFUSED = "[The user sent a message here that was refused because it was too long. You have not seen it.]"

# How long closing a disconnected chat may wait for its running tool to stop.
_CLOSE_TIMEOUT_S = 10.0
# How long one event may take to go out. A client that stays connected and reads nothing would
# otherwise keep its turn for as long as it likes. It shows only once the buffers of the connection
# are full: until then the turn is ended by the limits of its tools and its model calls.
_SEND_TIMEOUT_S = 30.0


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
    content: str


class ChatRequest(BaseModel):
    """The provider and the model are the server's settings (AGENT_PROVIDER, AGENT_MODEL): the
    caps on requests and steps are set for them. A request that names one is refused, rather
    than answered by another model than it asked for."""

    model_config = ConfigDict(extra="forbid")
    messages: Annotated[list[ChatMessage], Field(min_length=1, max_length=MAX_MESSAGES)]
    # Older messages of this chat that the browser did not send:
    left_out: Annotated[int, Field(ge=0, le=1_000_000)] = 0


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


class History(NamedTuple):
    messages: list[ChatMessage]
    left_out: int  # older messages that are not in it
    shortened: int  # messages in it without their middle


def _fit_old(message: ChatMessage) -> tuple[ChatMessage, bool]:
    """An older message as the model gets it, and whether its middle is left out."""
    text = message.content
    if message.role == "user" and len(text) > MAX_PROMPT_CHARS:
        return ChatMessage(role="user", content=_REFUSED), False
    if len(text) <= MAX_OLD_MESSAGE_CHARS:
        return message, False
    end = (MAX_OLD_MESSAGE_CHARS - len(_MIDDLE_LEFT_OUT)) // 2
    return ChatMessage(role=message.role, content=text[:end] + _MIDDLE_LEFT_OUT + text[-end:]), True


def fit_history(messages: list[ChatMessage], budget: int = MAX_HISTORY_CHARS) -> History:
    """The newest messages whose text fits in budget, starting with a user message.

    The newest message is always kept as it is; agent_chat refuses one over MAX_PROMPT_CHARS.
    """
    kept = [(messages[-1], False)]
    total = len(messages[-1].content)
    for message in reversed(messages[-MAX_HISTORY_MESSAGES:-1]):
        fitted = _fit_old(message)
        total += len(fitted[0].content)
        if total > budget:
            break
        kept.append(fitted)
    kept.reverse()
    while len(kept) > 1 and kept[0][0].role != "user":
        kept.pop(0)
    return History([m for m, _ in kept], len(messages) - len(kept), sum(cut for _, cut in kept))


def _for_the_model(history: History) -> list[dict[str, str]]:
    messages = [m.model_dump() for m in history.messages]
    if history.left_out:
        messages[0]["content"] = (
            f"[Note from the server: this chat is long, so {history.left_out} earlier message(s) are not "
            "shown to you. If you need something from them, ask the user; do not guess.]\n\n"
            + messages[0]["content"]
        )
    return messages


async def _agent_events(req: ChatRequest) -> AsyncIterator[str]:
    """Run one agent turn and encode each event as a server-sent event line."""
    history = fit_history(req.messages)
    history = history._replace(left_out=history.left_out + req.left_out)
    if history.left_out or history.shortened:
        yield _sse({"type": "history", "left_out": history.left_out, "shortened": history.shortened})
    turn = run_agent_turn(
        _for_the_model(history),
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


class _DoesNotRead(Exception):
    pass


class _ClosingStreamingResponse(StreamingResponse):
    """StreamingResponse that always closes its body generator when the response ends, which it does
    also when the client takes nothing for _SEND_TIMEOUT_S.

    On a client disconnect Starlette cancels the response, but if the generator was paused at a
    yield (waiting for the send) it is only closed whenever it is garbage-collected. Closing it here
    runs the agent's cleanup (cancelling a running tool) right away.
    """

    async def stream_response(self, send: Send) -> None:
        async def send_in_time(message: Message) -> None:
            sending = asyncio.timeout(_SEND_TIMEOUT_S)
            try:
                async with sending:
                    await send(message)
            except TimeoutError as exc:
                if not sending.expired():
                    raise
                raise _DoesNotRead from exc

        try:
            await super().stream_response(send_in_time)
        except _DoesNotRead:
            logger.info("A chat was ended: its client did not read for %g s", _SEND_TIMEOUT_S)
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
