import asyncio

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError

from app.agent.agent_controller import require_trusted_caller
from app.dependencies import ALLOWED_ORIGINS, run_service

router = APIRouter()

class StartRunRequest(BaseModel):
    tool_id: str
    params: dict = {}

@router.get("/api/tools")
def list_tools():
    return {"tools": run_service.list_tools()}

@router.post("/api/runs", dependencies=[Depends(require_trusted_caller)])
async def start_run(req: StartRunRequest):
    try:
        run = run_service.start_run(req.tool_id, req.params)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_url=False, include_context=False, include_input=False))
    return {"run_id": run.run_id, "tool_id": run.tool_id}

@router.get("/api/runs/{run_id}")
def get_run(run_id: str):
    run = run_service.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return {
        "run_id": run.run_id,
        "tool_id": run.tool_id,
        "logs": run.logs,
        "result": run.result.model_dump() if run.result else None,
    }

@router.websocket("/ws/runs/{run_id}")
async def stream_run(websocket: WebSocket, run_id: str):
    run = run_service.get_run(run_id)
    if not run:
        await websocket.close(code=4004)
        return

    origin = websocket.headers.get("origin")
    if origin is not None and origin not in ALLOWED_ORIGINS:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    # No awaits between subscribing and snapshotting: the run publishes synchronously, so the
    # queue receives exactly the events after this snapshot and nothing is lost or duplicated.
    queue: asyncio.Queue = asyncio.Queue()
    run.subscribers.add(queue)
    snapshot = list(run.logs)
    finished = run.result
    try:
        for line in snapshot:
            await websocket.send_json({"type": "log", "line": line})
        if finished is not None:
            # Run already ended (a result is always set before the end); nothing more will be queued.
            await websocket.send_json({"type": "result", "data": finished.model_dump()})
            return
        while True:
            event = await queue.get()
            if event is None:
                break
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    finally:
        run.subscribers.discard(queue)
