"""WebDAV 实例备份路由."""

import logging
from collections.abc import AsyncIterator
from typing import Annotated, NoReturn
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse

from paper_plane_x_backend.api.dependencies import (
    AppSettingsDep,
    BackupManagerDep,
    DBDep,
)
from paper_plane_x_backend.schemas.api import (
    BackupFileListResponse,
    BackupJob,
    BackupRunRequest,
    BackupSettingsResponse,
    BackupSettingsUpdate,
)
from paper_plane_x_backend.services.app_settings import AppSettingsRepositoryError
from paper_plane_x_backend.services.backup.webdav import BackupError, WebDavClient

router = APIRouter(prefix="/settings/backup", tags=["settings"])
logger = logging.getLogger(__name__)


def _raise_backup_error(exc: BackupError) -> NoReturn:
    logger.warning(
        "event=backup.error status=%s code=%s message=%s",
        exc.status,
        exc.code,
        str(exc),
    )
    raise HTTPException(
        status_code=exc.status,
        detail={"code": exc.code, "message": str(exc)},
    ) from exc


def _raise_settings_error(exc: AppSettingsRepositoryError) -> NoReturn:
    status_map = {
        "invalid_url": status.HTTP_422_UNPROCESSABLE_CONTENT,
        "password_required": status.HTTP_422_UNPROCESSABLE_CONTENT,
        "io_error": status.HTTP_500_INTERNAL_SERVER_ERROR,
    }
    code = status_map.get(exc.error_code, status.HTTP_400_BAD_REQUEST)
    logger.warning(
        "event=backup.settings_error status=%s code=%s message=%s",
        code,
        exc.error_code,
        exc.message,
    )
    raise HTTPException(
        status_code=code,
        detail={"code": exc.error_code, "message": exc.message},
    ) from exc


async def _open_archive(
    name: str,
    app_settings: AppSettingsDep,
) -> AsyncIterator[httpx.Response]:
    """从 WebDAV 流式打开指定备份归档，供下载路由透传字节。"""
    try:
        client = WebDavClient.from_config(app_settings.get_backup())
        async with client.open_archive_stream(name) as response:
            yield response
    except BackupError as exc:
        _raise_backup_error(exc)


@router.get(
    "",
    response_model=BackupSettingsResponse,
    summary="获取 WebDAV 备份配置",
)
def get_backup_settings(app_settings: AppSettingsDep) -> BackupSettingsResponse:
    """获取当前 WebDAV 备份连接配置（不包含明文密码）。"""
    logger.debug("event=backup.settings_get_request_received")
    return BackupSettingsResponse.from_config(app_settings.get_backup())


@router.put(
    "",
    response_model=BackupSettingsResponse,
    summary="更新 WebDAV 备份配置",
    responses={422: {"description": "WebDAV 配置参数非法"}},
)
def update_backup_settings(
    app_settings: AppSettingsDep,
    request: BackupSettingsUpdate,
) -> BackupSettingsResponse:
    """保存 WebDAV 备份连接配置到 app_settings.toml。"""
    try:
        cfg = app_settings.update_backup(
            url=request.url,
            username=request.username,
            password=request.password.get_secret_value() if request.password else None,
            concurrency=request.concurrency,
        )
    except AppSettingsRepositoryError as exc:
        _raise_settings_error(exc)
    logger.info("event=backup.settings_updated url=%s", cfg.url)
    return BackupSettingsResponse.from_config(cfg)


@router.get(
    "/files",
    response_model=BackupFileListResponse,
    summary="列出远端备份归档",
    responses={
        409: {"description": "尚未保存 WebDAV 配置"},
        502: {"description": "远端 WebDAV 请求失败"},
    },
)
def list_backup_files(app_settings: AppSettingsDep) -> BackupFileListResponse:
    """列出远端 WebDAV 目录中的已有备份归档。"""
    logger.debug("event=backup.files_list_request_received")
    try:
        client = WebDavClient.from_config(app_settings.get_backup())
        items = client.list_archives()
    except BackupError as exc:
        _raise_backup_error(exc)
    return BackupFileListResponse(items=items)


@router.post(
    "/run",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=BackupJob,
    summary="触发全量实例备份",
    responses={409: {"description": "尚未配置 WebDAV 或已有写入/备份进行中"}},
)
async def run_backup(
    manager: BackupManagerDep,
    db: DBDep,
    app_settings: AppSettingsDep,
    _body: BackupRunRequest,
) -> BackupJob:
    """触发一次全量实例备份；若已有写入或备份任务运行则返回 409。"""
    logger.info("event=backup.run_request_received")
    try:
        client = WebDavClient.from_config(app_settings.get_backup())
        return manager.start(client, db, app_settings)
    except BackupError as exc:
        _raise_backup_error(exc)


@router.post(
    "/cancel",
    response_model=BackupJob,
    summary="取消正在进行的备份",
    responses={409: {"description": "当前没有正在运行的备份任务"}},
)
def cancel_backup(manager: BackupManagerDep) -> BackupJob:
    """取消当前正在运行的实例备份任务。"""
    logger.info("event=backup.cancel_request_received")
    try:
        return manager.cancel()
    except BackupError as exc:
        _raise_backup_error(exc)


@router.get(
    "/status",
    response_model=BackupJob | None,
    summary="查询最近一次备份状态",
)
def get_backup_status(manager: BackupManagerDep) -> BackupJob | None:
    """查询最近一次备份任务的当前阶段。"""
    logger.debug("event=backup.status_get_request_received")
    return manager.job


@router.get(
    "/files/{name}",
    response_class=StreamingResponse,
    summary="流式下载指定备份归档",
    responses={
        404: {"description": "备份归档不存在"},
        409: {"description": "尚未保存 WebDAV 配置"},
        502: {"description": "远端 WebDAV 下载失败"},
    },
)
async def download_backup_file(
    name: str,
    upstream: Annotated[httpx.Response, Depends(_open_archive)],
) -> StreamingResponse:
    """流式下载远端 WebDAV 中的指定 `.tar.gz` 备份文件。"""
    logger.info("event=backup.file_download_request_received name=%s", name)
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    length = upstream.headers.get("Content-Length")
    if length is not None:
        headers["Content-Length"] = length
    return StreamingResponse(
        upstream.aiter_raw(),
        media_type="application/gzip",
        headers=headers,
    )
