import asyncio
import contextlib
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.agent.agent_controller import router as agent_router
from app.api.controller import router as runs_router
from app.api.workspace_controller import router as workspace_router
from app.dependencies import ALLOWED_ORIGINS
from app.registry import registry
from app.services import memory_guard


@asynccontextmanager
async def lifespan(_app: FastAPI):
    registry.discover_and_sync()
    guard = asyncio.create_task(memory_guard.watch())
    yield
    guard.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await guard


class NoFraming:
    """No other site may show an answer of this server in a frame: it could put the page, invisible,
    under the visitor's mouse and lead their clicks to Run or Send. Those requests come from the
    page itself, so require_trusted_caller lets them pass. Not only for the page: /docs can send
    requests too. (Plain ASGI: the chat's stream goes through as it is.)"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = "frame-ancestors 'none'"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


# The build gives every file under /assets a name that changes with its content. The other files
# keep theirs, so the browser asks for them again at each visit: without this it may show the page
# of before a deploy for days, against the new API.
_KEEP = {"Cache-Control": "max-age=31536000, immutable"}
_ASK_AGAIN = {"Cache-Control": "no-cache"}


def mount_frontend(target_app: FastAPI, dist_dir: str | Path | None) -> bool:
    """Serve a built SPA from dist_dir at `/` after API/WS routes are registered."""
    if not dist_dir:
        return False
    root = Path(dist_dir).resolve()
    index_file = root / "index.html"
    if not root.is_dir() or not index_file.is_file():
        return False

    @target_app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        full_path = full_path.lstrip("/")  # "//assets/x" too is below root, not a path of this machine
        if "\0" in full_path or full_path in {"api", "ws"} or full_path.startswith(("api/", "ws/")):
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            candidate = (root / full_path).resolve()
            is_asset = candidate.is_relative_to(root / "assets")
            if candidate.is_relative_to(root) and candidate.is_file():
                return FileResponse(candidate, headers=_KEEP if is_asset else _ASK_AGAIN)
            if is_asset:  # of an older build: the page in its place would be run as a script
                raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(index_file, headers=_ASK_AGAIN)

    return True


# The largest request body the server reads, in bytes; a longer one is answered with 413.
# Only the chat takes more (agent_controller.MAX_CHAT_BODY_BYTES): the browser sends its history.
MAX_BODY_BYTES = 100_000

app = FastAPI(title="HW Workbench API", lifespan=lifespan, max_body_size=MAX_BODY_BYTES)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(NoFraming)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(runs_router)
app.include_router(workspace_router)
app.include_router(agent_router)

mount_frontend(app, os.getenv("FRONTEND_DIST"))
