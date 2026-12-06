"""FastAPI 依赖注入."""

import logging
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.routing import APIRoute

from paper_plane_x_backend.services import (
    Database,
    get_db,
)
from paper_plane_x_backend.services.app_settings import (
    AppSettingsRepository,
    get_app_settings_repo,
)
from paper_plane_x_backend.services.backup.manager import (
    BackupManager,
    get_backup_manager_service,
)
from paper_plane_x_backend.services.data_process_tasks.lifecycle import (
    get_data_process_task_manager,
)
from paper_plane_x_backend.services.data_process_tasks.task_manager import (
    DataProcessTaskManager,
)
from paper_plane_x_backend.services.pdf_parser.jobs import (
    PdfJobs,
    get_pdf_jobs_service,
)
from paper_plane_x_backend.services.project.export_jobs import (
    ProjectExportManager,
    get_project_export_manager_service,
)
from paper_plane_x_backend.services.write_gate import write_gate

logger = logging.getLogger(__name__)

_BACKUP_EXEMPT_POST_ROUTES = frozenset(
    {"/settings/backup/run", "/settings/backup/cancel"}
)


def get_database() -> Database:
    """获取数据库实例的依赖函数."""
    db = get_db()
    logger.debug("event=api.database_dependency_resolved")
    return db


def get_task_manager() -> DataProcessTaskManager:
    """获取 data-process 任务管理器单例依赖。"""
    task_manager = get_data_process_task_manager()
    logger.debug("event=api.task_manager_dependency_resolved")
    return task_manager


def get_app_settings() -> AppSettingsRepository:
    """获取应用动态配置仓库单例依赖。"""
    repo = get_app_settings_repo()
    logger.debug("event=api.app_settings_dependency_resolved")
    return repo


def get_pdf_jobs() -> PdfJobs:
    """获取独立 PDF 任务管理器单例依赖。"""
    jobs = get_pdf_jobs_service()
    logger.debug("event=api.pdf_jobs_dependency_resolved")
    return jobs


def get_project_export_manager() -> ProjectExportManager:
    """获取项目导出任务管理器单例依赖。"""
    manager = get_project_export_manager_service()
    logger.debug("event=api.project_export_manager_dependency_resolved")
    return manager


def get_backup_manager() -> BackupManager:
    """获取 WebDAV 备份管理器单例依赖。"""
    manager = get_backup_manager_service()
    logger.debug("event=api.backup_manager_dependency_resolved")
    return manager


async def require_write_gate(request: Request) -> AsyncIterator[None]:
    """在非只读请求执行期间持有写租约；若备份正在采集快照则返回 409。"""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        yield
        return

    route = request.scope.get("route")
    raw_path = route.path if isinstance(route, APIRoute) else request.url.path
    if (
        request.method == "POST"
        and raw_path.removeprefix("/api/v1") in _BACKUP_EXEMPT_POST_ROUTES
    ):
        yield
        return

    with write_gate.try_write() as admitted:
        if not admitted:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "backup_busy",
                    "message": "A data backup is capturing files; try again shortly.",
                },
            )
        yield


# 类型别名，用于路由函数参数注解
DBDep = Annotated[Database, Depends(get_database)]
TaskManagerDep = Annotated[DataProcessTaskManager, Depends(get_task_manager)]
AppSettingsDep = Annotated[AppSettingsRepository, Depends(get_app_settings)]
PdfJobsDep = Annotated[PdfJobs, Depends(get_pdf_jobs)]
ExportManagerDep = Annotated[ProjectExportManager, Depends(get_project_export_manager)]
BackupManagerDep = Annotated[BackupManager, Depends(get_backup_manager)]
