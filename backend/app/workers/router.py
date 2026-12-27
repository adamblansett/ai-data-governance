"""FastAPI endpoints for inspecting Celery Beat schedules and triggering worker tasks."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.security import Principal, require_role
from app.core.telemetry import TelemetryRegistry, get_telemetry
from app.db.session import get_app_settings, get_db_manager
from app.workers.celery_app import SCHEDULED_TASKS
from app.workers.tasks import CELERY_TASK_REGISTRY, TASK_EXECUTORS

router = APIRouter(prefix="/workers", tags=["workers"])


class ScheduledTaskResponse(BaseModel):
    """Metadata describing a configured Celery Beat periodic task."""

    task_key: str
    celery_task_name: str
    schedule_cron: str
    description: str
    domain: str


class WorkerSchedulesResponse(BaseModel):
    """Overview of configured Celery Beat periodic schedules and execution mode."""

    eager_mode: bool
    timezone: str = "UTC"
    total_schedules: int
    schedules: list[ScheduledTaskResponse]


class WorkerTaskRunResponse(BaseModel):
    """Result returned when triggering a scheduled governance worker task."""

    task_key: str
    celery_task_name: str
    execution_mode: Literal["eager", "queued"]
    status: Literal["succeeded", "queued"]
    task_id: str | None = None
    result: dict[str, Any] = Field(default_factory=dict)


@router.get("/schedules", response_model=WorkerSchedulesResponse)
async def list_worker_schedules(
    _: Principal = Depends(require_role("viewer")),
    settings: Settings = Depends(get_app_settings),
) -> WorkerSchedulesResponse:
    """List all configured Celery Beat periodic governance tasks."""
    schedules = [
        ScheduledTaskResponse(
            task_key=spec.task_key,
            celery_task_name=spec.celery_task_name,
            schedule_cron=spec.schedule_cron,
            description=spec.description,
            domain=spec.domain,
        )
        for spec in SCHEDULED_TASKS.values()
    ]
    return WorkerSchedulesResponse(
        eager_mode=settings.celery_task_always_eager,
        total_schedules=len(schedules),
        schedules=schedules,
    )


@router.post("/tasks/{task_key}/run", response_model=WorkerTaskRunResponse)
async def run_worker_task(
    task_key: str,
    request: Request,
    _: Principal = Depends(require_role("analyst")),
    settings: Settings = Depends(get_app_settings),
    telemetry: TelemetryRegistry = Depends(get_telemetry),
) -> WorkerTaskRunResponse:
    """Trigger a scheduled governance worker task inline (eager) or via Celery broker."""
    spec = SCHEDULED_TASKS.get(task_key)
    if spec is None or task_key not in TASK_EXECUTORS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown worker task key '{task_key}'.",
        )

    if settings.celery_task_always_eager:
        db = get_db_manager(request)
        result = await TASK_EXECUTORS[task_key](db, telemetry)
        return WorkerTaskRunResponse(
            task_key=spec.task_key,
            celery_task_name=spec.celery_task_name,
            execution_mode="eager",
            status="succeeded",
            task_id=None,
            result=result,
        )

    celery_task = CELERY_TASK_REGISTRY[task_key]
    async_res = celery_task.delay()
    return WorkerTaskRunResponse(
        task_key=spec.task_key,
        celery_task_name=spec.celery_task_name,
        execution_mode="queued",
        status="queued",
        task_id=str(async_res.id),
        result={},
    )
