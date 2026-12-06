"""Project ZIP job routes; file serving never reveals local artifact paths."""

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from paper_plane_x_backend.api.dependencies import DBDep, ExportManagerDep
from paper_plane_x_backend.schemas.api.project import ProjectExportRequest
from paper_plane_x_backend.schemas.api.project_exports import (
    ProjectExportJob,
    ProjectExportJobListResponse,
    ProjectExportStatus,
)
from paper_plane_x_backend.services.project.export_jobs import ProjectExportError
from paper_plane_x_backend.services.project.repository import (
    ProjectRepository,
    ProjectRepositoryError,
)

router = APIRouter(prefix="/projects/{project_id}/exports", tags=["project-exports"])


def _with_effective_expiry(job: ProjectExportJob, now: datetime) -> ProjectExportJob:
    """只读投影过期状态，避免 GET 请求绕过 write_gate 修改 SQLite 或删除文件。"""
    if (
        job.status == ProjectExportStatus.COMPLETED
        and job.expires_at is not None
        and job.expires_at <= now
    ):
        return job.model_copy(update={"status": ProjectExportStatus.EXPIRED})
    return job


def _ensure_project(db: DBDep, project_id: str) -> None:
    try:
        ProjectRepository(db).ensure_exists(project_id)
    except ProjectRepositoryError as exc:
        raise HTTPException(404, exc.message) from exc


@router.post("", response_model=ProjectExportJob, status_code=202)
async def create_export(
    project_id: str, request: ProjectExportRequest, db: DBDep, manager: ExportManagerDep
) -> ProjectExportJob:
    _ensure_project(db, project_id)
    try:
        return manager.submit(project_id, request)
    except ProjectExportError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("", response_model=ProjectExportJobListResponse)
def list_exports(
    project_id: str, db: DBDep, manager: ExportManagerDep
) -> ProjectExportJobListResponse:
    _ensure_project(db, project_id)
    now = datetime.now(timezone.utc)
    items = [
        _with_effective_expiry(job, now) for job in manager.repo.list_jobs(project_id)
    ]
    return ProjectExportJobListResponse(items=items)


@router.get("/{export_id}", response_model=ProjectExportJob)
def get_export(
    project_id: str, export_id: str, db: DBDep, manager: ExportManagerDep
) -> ProjectExportJob:
    _ensure_project(db, project_id)
    record = manager.repo.get(export_id, project_id)
    if record is None:
        raise HTTPException(404, "Export not found")
    return _with_effective_expiry(record.job, datetime.now(timezone.utc))


@router.post("/{export_id}/cancel", response_model=ProjectExportJob)
def cancel_export(
    project_id: str, export_id: str, db: DBDep, manager: ExportManagerDep
) -> ProjectExportJob:
    _ensure_project(db, project_id)
    try:
        return manager.cancel(project_id, export_id)
    except ProjectExportError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/{export_id}/download")
def download_export(
    project_id: str, export_id: str, db: DBDep, manager: ExportManagerDep
) -> FileResponse:
    _ensure_project(db, project_id)
    record = manager.repo.get(export_id, project_id)
    if record is None:
        raise HTTPException(404, "Export not found")
    job = record.job
    if job.status == ProjectExportStatus.EXPIRED or (
        job.expires_at is not None and job.expires_at <= datetime.now(timezone.utc)
    ):
        raise HTTPException(410, "Export expired; start a new export")
    if job.status != ProjectExportStatus.COMPLETED:
        raise HTTPException(409, "Export is not ready for download")
    if record.artifact_path is None or not record.artifact_path.is_file():
        raise HTTPException(410, "Export file no longer exists; start a new export")
    return FileResponse(
        record.artifact_path, filename=job.download_name, media_type="application/zip"
    )
