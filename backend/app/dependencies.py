"""Shared service singletons used by every router (runs, workspace, agent).

Routers import from here so they all see the same run history and workspace root.
"""

from app.registry import registry
from app.services.run_service import RunService
from app.services.workspace_service import WorkspaceService

workspace_service = WorkspaceService()
run_service = RunService(registry=registry)

# Browser origins allowed to call the API (the Vite dev server).
ALLOWED_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]
