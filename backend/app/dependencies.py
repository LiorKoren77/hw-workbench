"""Shared service singletons used by every router (runs, workspace, agent).

Routers import from here so they all see the same run history and workspace root.
"""

from starlette.requests import HTTPConnection

from app.registry import registry
from app.services.run_service import RunService
from app.services.workspace_service import WorkspaceService

workspace_service = WorkspaceService()
run_service = RunService(registry=registry)

# Browser origins allowed to call the API (the Vite dev server). Vite falls back to 5174
# when 5173 is already taken by another dev server.
ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
]


def is_allowed_origin(conn: HTTPConnection) -> bool:
    """Allow requests with no Origin, a configured dev origin, or the server's own origin."""
    origin = conn.headers.get("origin")
    if origin is None or origin in ALLOWED_ORIGINS:
        return True
    host = conn.headers.get("host", "").strip()
    if not host:
        return False
    forwarded_proto = conn.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if forwarded_proto in {"http", "https"}:
        scheme = forwarded_proto
    else:
        raw_scheme = conn.url.scheme.lower()
        scheme = {"ws": "http", "wss": "https"}.get(raw_scheme, raw_scheme)
    host_lower = host.lower()
    if scheme == "https" and host_lower.endswith(":443"):
        host_lower = host_lower[:-4]
    elif scheme == "http" and host_lower.endswith(":80"):
        host_lower = host_lower[:-3]
    return origin.lower() == f"{scheme}://{host_lower}"
