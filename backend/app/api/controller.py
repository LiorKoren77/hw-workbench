import asyncio

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.dependencies import run_service

router = APIRouter()

class StartRunRequest(BaseModel):
    tool_id: str
    params: dict = {}

@router.get("/api/tools")
def list_tools():
    return {"tools": run_service.list_tools()}

@router.post("/api/runs")
async def start_run(req: StartRunRequest):
    try:
        run = run_service.start_run(req.tool_id, req.params)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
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

    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue()
    run.subscribers.add(queue)
    try:
        for line in list(run.logs):
            await websocket.send_json({"type": "log", "line": line})
        if run.result is not None:
            await websocket.send_json({"type": "result", "data": run.result.model_dump()})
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
