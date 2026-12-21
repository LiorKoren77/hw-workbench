from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.agent_controller import router as agent_router
from app.api.controller import router as runs_router
from app.api.workspace_controller import router as workspace_router
from app.dependencies import ALLOWED_ORIGINS
from app.registry import registry


@asynccontextmanager
async def lifespan(_app: FastAPI):
    registry.discover_and_sync()
    yield


app = FastAPI(title="HW Workbench API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(runs_router)
app.include_router(workspace_router)
app.include_router(agent_router)
