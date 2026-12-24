import asyncio
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, ValidationError

from app.agent.agent_controller import require_trusted_caller
from app.dependencies import is_allowed_origin, run_service
from app.services.run_service import TooManyRuns

router = APIRouter()

# For one message to a viewer. One that takes nothing for this long is dropped: it would keep
# its run's log in memory. The server's own ping does not find it: it waits in the same queue.
SEND_TIMEOUT_S = 30.0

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
    except TooManyRuns as e:
        raise HTTPException(status_code=429, detail=str(e))
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_url=False, include_context=False, include_input=False))
    return {"run_id": run.run_id, "tool_id": run.tool_id}

@router.get("/api/runs/{run_id}")
async def get_run(run_id: str, since: Annotated[int, Query(ge=0)] = 0):
    """The run so far. A page that asks again gives the `seen` of the last answer as `since`, and
    gets only the lines after it. Async, so that the log cannot change while it is read: runs
    write theirs on the event loop, and a plain function would read it in another thread."""
    run = run_service.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    logs, seen = run.lines_since(since)
    return {
        "run_id": run.run_id,
        "tool_id": run.tool_id,
        "logs": logs,
        "seen": seen,
        "result": run.result.model_dump() if run.result else None,
    }

@router.post("/api/runs/{run_id}/stop", dependencies=[Depends(require_trusted_caller)])
async def stop_run(run_id: str):
    """Stop a run that waits or is going on. Its result, which says so, comes when its processes
    are gone, as every result does: over the WebSocket or with get_run."""
    if not run_service.get_run(run_id):
        raise HTTPException(status_code=404, detail="Run not found")
    return {"run_id": run_id, "stopped": run_service.stop_run(run_id)}

@router.websocket("/ws/runs/{run_id}")
async def stream_run(websocket: WebSocket, run_id: str):
    run = run_service.get_run(run_id)
    if not run:
        await websocket.close(code=4004)
        return

    if not is_allowed_origin(websocket):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    news = asyncio.Event()
    run.viewers.add(news)
    seen, result_sent = 0, False
    try:
        while True:
            # Cleared and read before anything is awaited, so no line, result or end is missed.
            news.clear()
            ended = run.ended.is_set()
            line, seen = run.next_line(seen)
            if line is not None:
                async with asyncio.timeout(SEND_TIMEOUT_S):
                    await websocket.send_json({"type": "log", "line": line})
            elif run.result is not None and not result_sent:
                result_sent = True
                async with asyncio.timeout(SEND_TIMEOUT_S):
                    await websocket.send_json({"type": "result", "data": run.result.model_dump()})
            elif ended:
                break
            else:
                await news.wait()
    except (WebSocketDisconnect, TimeoutError):
        pass
    finally:
        run.viewers.discard(news)
