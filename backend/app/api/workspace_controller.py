from fastapi import APIRouter, HTTPException, Query

from app.dependencies import workspace_service

router = APIRouter(prefix="/api/workspace", tags=["workspace"])

@router.get("/tree")
def get_tree():
    return workspace_service.get_file_tree().model_dump()

@router.get("/file")
def get_file(path: str = Query(..., description="Relative path inside workspace")):
    try:
        content = workspace_service.read_file(path)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"path": path, "content": content}

@router.get("/schema")
def get_schema():
    try:
        return workspace_service.get_soc_spec().model_dump()
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
