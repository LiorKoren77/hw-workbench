import json

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from app.dependencies import workspace_service

router = APIRouter(prefix="/api/workspace", tags=["workspace"])

@router.get("/tree")
def get_tree():
    return workspace_service.get_file_tree().model_dump()

@router.get("/file")
def get_file(path: str = Query(..., description="Relative path inside workspace")):
    if "\x00" in path:
        raise HTTPException(status_code=400, detail="Invalid path: contains NUL byte")
    try:
        content = workspace_service.read_file(path)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (ValueError, OSError) as e:
        raise HTTPException(status_code=400, detail=f"Cannot read file '{path}': {e}")
    return {"path": path, "content": content}

@router.get("/schema")
def get_schema():
    try:
        return workspace_service.get_soc_spec().model_dump()
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=422, detail=f"spec/soc_spec.json is not valid JSON: {e}")
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:5]
        )
        raise HTTPException(
            status_code=422,
            detail=f"spec/soc_spec.json does not match the schema ({e.error_count()} error(s)): "
            + problems,
        )
    except OSError as e:
        raise HTTPException(status_code=404, detail=f"Cannot read spec/soc_spec.json: {e}")
    except ValueError as e:  # too large, or not text
        raise HTTPException(status_code=422, detail=f"Cannot read spec/soc_spec.json: {e}")
