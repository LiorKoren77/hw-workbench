import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from app.agent.agent_controller import router as agent_router
from app.api.controller import router as runs_router
from app.api.workspace_controller import router as workspace_router
from app.dependencies import ALLOWED_ORIGINS
from app.registry import registry


@asynccontextmanager
async def lifespan(_app: FastAPI):
    registry.discover_and_sync()
    yield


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
        if full_path in {"api", "ws"} or full_path.startswith(("api/", "ws/")):
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            candidate = (root / full_path).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(index_file)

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


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(runs_router)
app.include_router(workspace_router)
app.include_router(agent_router)

mount_frontend(app, os.getenv("FRONTEND_DIST"))
