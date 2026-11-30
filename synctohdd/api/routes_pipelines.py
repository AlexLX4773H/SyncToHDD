from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel
from typing import List, Dict, Any
from synctohdd.config import AppConfig, PipelineConfig, load_config, save_config
from synctohdd.engine.manager import sync_manager

router = APIRouter(prefix="/api/pipelines", tags=["Pipelines"])

class PipelineRunRequest(BaseModel):
    dry_run: bool = False

def validate_pipeline(pipeline: PipelineConfig, config: AppConfig) -> None:
    """Raise HTTP 400 if the pipeline has no name, no steps, or references unknown sync pairs."""
    error = config.pipeline_error(pipeline)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)

@router.get("", response_model=List[PipelineConfig])
def list_pipelines():
    """Retrieve all configured pipelines, ordered by name."""
    return load_config().get_sorted_pipelines()

@router.post("", response_model=PipelineConfig, status_code=status.HTTP_201_CREATED)
def create_pipeline(pipeline: PipelineConfig):
    """Add a new pipeline to configuration."""
    config = load_config()
    validate_pipeline(pipeline, config)
    pipeline.ensure_id(config.pipelines)

    if any(p.id == pipeline.id for p in config.pipelines):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"A pipeline with ID '{pipeline.id}' already exists",
        )

    config.pipelines.append(pipeline)
    save_config(config)
    return pipeline

@router.get("/{pipeline_id}", response_model=PipelineConfig)
def get_pipeline(pipeline_id: str):
    """Retrieve a single pipeline by ID."""
    pipeline = load_config().get_pipeline_by_id(pipeline_id)
    if not pipeline:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")
    return pipeline

@router.put("/{pipeline_id}", response_model=PipelineConfig)
def update_pipeline(pipeline_id: str, updated: PipelineConfig):
    """Update an existing pipeline (its ID is preserved)."""
    config = load_config()
    existing = config.get_pipeline_by_id(pipeline_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")

    validate_pipeline(updated, config)
    updated.id = existing.id
    config.pipelines[config.pipelines.index(existing)] = updated
    save_config(config)
    return updated

@router.delete("/{pipeline_id}")
def delete_pipeline(pipeline_id: str):
    """Delete a pipeline from configuration."""
    config = load_config()
    existing = config.get_pipeline_by_id(pipeline_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")

    config.pipelines.remove(existing)
    save_config(config)
    return {"message": f"Pipeline '{existing.name}' deleted successfully"}

@router.post("/{pipeline_id}/run", response_model=Dict[str, Any])
async def run_pipeline(pipeline_id: str, req: PipelineRunRequest = PipelineRunRequest()):
    """Queue every step of a pipeline to run in order (starts immediately if the engine is idle)."""
    config = load_config()
    pipeline = config.get_pipeline_by_id(pipeline_id)
    if not pipeline:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")

    try:
        return await sync_manager.enqueue_pipeline(pipeline, dry_run=req.dry_run, config=config)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
