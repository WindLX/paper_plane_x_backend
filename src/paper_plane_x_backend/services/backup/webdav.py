"""WebDAV 增量备份传输客户端（管理扁平的 papers/*.tar 与 snapshots/*.tar.gz，带瞬时错误重试）。"""

import logging
import os
import ssl
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import Self, TypeVar
from urllib.parse import quote, unquote

import httpx
from pydantic import SecretStr

from paper_plane_x_backend.models.app_settings import WebDavBackupConfig
from paper_plane_x_backend.schemas.api.backup import BackupFile

logger = logging.getLogger(__name__)

_DAV_NS = {"d": "DAV:"}
_LIST_TIMEOUT = 30.0
_TRANSFER_TIMEOUT = httpx.Timeout(connect=30.0, write=120.0, read=600.0, pool=30.0)
_CHUNK_BYTES = 256 * 1024
_RETRYABLE_STATUSES = frozenset({423, 429, 500, 502, 503, 504})
_RETRY_BACKOFFS = (0.5, 1.5, 3.0)
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop>'
    b"<d:resourcetype/><d:getcontentlength/><d:getlastmodified/>"
    b"</d:prop></d:propfind>"
)

_T = TypeVar("_T")


class BackupCanceled(Exception):
    """用户主动取消正在运行的备份任务。"""


class BackupError(Exception):
    """WebDAV 备份传输或执行边界错误，直接映射为 HTTP 状态与错误码。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _is_archive_name(name: str, *, suffix: str = ".tar.gz") -> bool:
    """仅允许顶层可见归档名，排除隐藏文件与路径分隔符。"""
    return (
        len(name) > len(suffix)
        and name.endswith(suffix)
        and not name.startswith(".")
        and not any(char in name for char in "/\\%")
        and all(char.isprintable() for char in name)
    )


def _parse_modified(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUSES
    return isinstance(exc, httpx.RequestError)


def _log_webdav_failure(action: str, exc: Exception) -> None:
    upstream_status = (
        exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    )
    detail = "" if isinstance(exc, httpx.HTTPStatusError) else str(exc)
    logger.warning(
        "event=backup.webdav_request_failed action=%s error_type=%s upstream_status=%s detail=%s",
        action,
        type(exc).__name__,
        upstream_status,
        detail,
    )


def _with_retry(action: str, fn: Callable[[], _T]) -> _T:
    for attempt in range(len(_RETRY_BACKOFFS) + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt < len(_RETRY_BACKOFFS) and _is_retryable(exc):
                time.sleep(_RETRY_BACKOFFS[attempt])
                continue
            _log_webdav_failure(action, exc)
            raise
    raise AssertionError("unreachable")


class WebDavClient:
    """WebDAV 远端备份客户端，管理 `papers/<paper_id>-<hash>.tar` 与 `snapshots/*.tar.gz`。"""

    def __init__(self, url: str, username: str, password: str) -> None:
        self.url = url.rstrip("/") + "/"
        self.username = username
        self._password = SecretStr(password)
        self._ensured_dirs: set[str] = set()
        self._dir_lock = Lock()

    @classmethod
    def from_config(cls, config: WebDavBackupConfig) -> Self:
        """从 AppSettings 的 WebDavBackupConfig 构造客户端；未完整配置时抛 409。"""
        if not config.url or not config.username or not config.password:
            raise BackupError(409, "not_configured", "Save WebDAV settings first.")
        return cls(
            url=config.url,
            username=config.username,
            password=config.password,
        )

    @property
    def _auth(self) -> tuple[str, str]:
        return self.username, self._password.get_secret_value()

    def _url(self, *segments: str, trailing_slash: bool = False) -> httpx.URL:
        base = httpx.URL(self.url)
        encoded = "/".join(quote(seg, safe="") for seg in segments if seg)
        path = base.raw_path.rstrip(b"/")
        if encoded:
            path = path + b"/" + encoded.encode()
        if trailing_slash:
            path = path + b"/"
        return base.copy_with(raw_path=path)

    def _snapshot_url(self, name: str) -> httpx.URL:
        if not _is_archive_name(name, suffix=".tar.gz"):
            raise BackupError(404, "archive_missing", "Backup file not found.")
        return self._url("snapshots", name)

    def _sync_client(self, *, timeout: float | httpx.Timeout) -> httpx.Client:
        return httpx.Client(
            auth=self._auth,
            timeout=timeout,
            follow_redirects=False,
            verify=ssl.create_default_context(),
        )

    def ensure_dir(self, *segments: str) -> None:
        """串行确保远端目录存在（全程持锁避免并发 MKCOL 触发 423 Locked）。"""
        with self._dir_lock:
            prefix: list[str] = []
            for seg in segments:
                prefix.append(seg)
                key = "/".join(prefix)
                if key in self._ensured_dirs:
                    continue
                target = self._url(*prefix, trailing_slash=True)

                def _mkcol(url: httpx.URL = target) -> None:
                    with self._sync_client(timeout=_LIST_TIMEOUT) as client:
                        resp = client.request("MKCOL", url)
                        if resp.status_code not in {200, 201, 204, 301, 405, 409}:
                            resp.raise_for_status()

                try:
                    _with_retry("mkcol", _mkcol)
                except httpx.HTTPError as exc:
                    raise BackupError(
                        502,
                        "webdav_error",
                        "WebDAV request failed. Check the directory, account, and permissions.",
                    ) from exc
                self._ensured_dirs.add(key)

    def list_bundle_archives(self, category: str) -> set[str]:
        """单次 PROPFIND 列出远端指定目录（papers/ 或 projects/）中已上传的 `.tar` 集合。"""
        base = self._url(category, trailing_slash=True)
        prefix = base.path.rstrip("/") + "/"

        def _propfind() -> ET.Element | None:
            with self._sync_client(timeout=_LIST_TIMEOUT) as client:
                response = client.request(
                    "PROPFIND",
                    base,
                    headers={
                        "Depth": "1",
                        "Content-Type": "application/xml; charset=utf-8",
                    },
                    content=_PROPFIND_BODY,
                )
                if response.status_code == 404:
                    return None
                response.raise_for_status()
            return ET.fromstring(response.content)

        try:
            root = _with_retry(f"list_{category}", _propfind)
        except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
            raise BackupError(
                502,
                "webdav_error",
                "WebDAV request failed. Check the directory, account, and permissions.",
            ) from exc

        if root is None:
            return set()

        found: set[str] = set()
        for entry in root.findall("d:response", _DAV_NS):
            href = entry.findtext("d:href", default="", namespaces=_DAV_NS)
            path = unquote(httpx.URL(href).path)
            if not path.startswith(prefix):
                continue
            name = path.removeprefix(prefix).rstrip("/")
            if _is_archive_name(name, suffix=".tar"):
                found.add(name)
        return found

    def upload_bundle_archive(
        self,
        category: str,
        archive_name: str,
        archive: Path,
        *,
        on_chunk: Callable[[int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> None:
        """直接 PUT 不可变的实体 tar 归档至 `<category>/<archive_name>`（含瞬时错误重试）。"""
        if not _is_archive_name(archive_name, suffix=".tar"):
            raise BackupError(
                422, "invalid_name", f"Invalid archive name: {archive_name}"
            )
        if should_cancel is not None and should_cancel():
            raise BackupCanceled()
        target = self._url(category, archive_name)
        total_bytes = archive.stat().st_size

        def _put() -> None:
            reported = 0

            def _iter_chunks() -> Iterator[bytes]:
                nonlocal reported
                with archive.open("rb") as payload:
                    while chunk := payload.read(_CHUNK_BYTES):
                        if should_cancel is not None and should_cancel():
                            raise BackupCanceled()
                        reported += len(chunk)
                        if on_chunk is not None:
                            on_chunk(len(chunk))
                        yield chunk

            try:
                with self._sync_client(timeout=_TRANSFER_TIMEOUT) as client:
                    resp = client.put(
                        target,
                        content=_iter_chunks(),
                        headers={"Content-Length": str(total_bytes)},
                    )
                    resp.raise_for_status()
            except Exception:
                # 若本次尝试失败且已累计字节进度，回退本次增量以便重试时进度准确。
                if reported and on_chunk is not None:
                    on_chunk(-reported)
                raise

        try:
            _with_retry(f"upload_{category}", _put)
        except BackupCanceled:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise BackupError(
                502,
                "webdav_error",
                "WebDAV request failed. Check the directory, account, and permissions.",
            ) from exc

    def publish_snapshot(
        self,
        archive: Path,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> None:
        """上传轻量快照包至 `snapshots/<name>`（先 `.partial` 后原子 MOVE）。"""
        if should_cancel is not None and should_cancel():
            raise BackupCanceled()
        self.ensure_dir("snapshots")
        temp_url = self._url("snapshots", f".{archive.name}.partial")
        final_url = self._url("snapshots", archive.name)
        total_bytes = archive.stat().st_size

        def _upload_and_move() -> None:
            def _iter_chunks() -> Iterator[bytes]:
                sent = 0
                with archive.open("rb") as payload:
                    while chunk := payload.read(_CHUNK_BYTES):
                        if should_cancel is not None and should_cancel():
                            raise BackupCanceled()
                        sent += len(chunk)
                        if on_progress is not None:
                            on_progress(sent, total_bytes)
                        yield chunk

            with self._sync_client(timeout=_TRANSFER_TIMEOUT) as client:
                put_resp = client.put(
                    temp_url,
                    content=_iter_chunks(),
                    headers={"Content-Length": str(total_bytes)},
                )
                put_resp.raise_for_status()
                if should_cancel is not None and should_cancel():
                    raise BackupCanceled()
                move_resp = client.request(
                    "MOVE",
                    temp_url,
                    headers={"Destination": str(final_url), "Overwrite": "F"},
                )
                move_resp.raise_for_status()

        try:
            _with_retry("publish_snapshot", _upload_and_move)
        except BackupCanceled:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise BackupError(
                502,
                "webdav_error",
                "WebDAV request failed. Check the directory, account, and permissions.",
            ) from exc

    def list_archives(self) -> list[BackupFile]:
        """列出远端 `snapshots/` 下的 `.tar.gz` 快照（按修改时间倒序；目录未创建时返回空列表）。"""
        base = self._url("snapshots", trailing_slash=True)
        prefix = base.path.rstrip("/") + "/"

        def _propfind() -> ET.Element | None:
            with self._sync_client(timeout=_LIST_TIMEOUT) as client:
                response = client.request(
                    "PROPFIND",
                    base,
                    headers={
                        "Depth": "1",
                        "Content-Type": "application/xml; charset=utf-8",
                    },
                    content=_PROPFIND_BODY,
                )
                if response.status_code == 404:
                    return None
                response.raise_for_status()
            return ET.fromstring(response.content)

        try:
            root = _with_retry("list", _propfind)
        except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
            raise BackupError(
                502,
                "webdav_error",
                "WebDAV request failed. Check the directory, account, and permissions.",
            ) from exc

        if root is None:
            return []

        archives: list[BackupFile] = []
        for entry in root.findall("d:response", _DAV_NS):
            href = entry.findtext("d:href", default="", namespaces=_DAV_NS)
            path = unquote(httpx.URL(href).path)
            if not path.startswith(prefix):
                continue
            prop = entry.find("d:propstat/d:prop", _DAV_NS)
            if (
                prop is None
                or prop.find("d:resourcetype/d:collection", _DAV_NS) is not None
            ):
                continue
            name = path.removeprefix(prefix)
            if not _is_archive_name(name, suffix=".tar.gz"):
                continue
            length_text = prop.findtext("d:getcontentlength", namespaces=_DAV_NS)
            size = int(length_text) if length_text and length_text.isdigit() else None
            modified_at = _parse_modified(
                prop.findtext("d:getlastmodified", namespaces=_DAV_NS)
            )
            archives.append(BackupFile(name=name, size=size, modified_at=modified_at))

        return sorted(
            archives,
            key=lambda item: (
                item.modified_at.timestamp() if item.modified_at else 0,
                item.name,
            ),
            reverse=True,
        )

    @asynccontextmanager
    async def open_archive_stream(self, name: str) -> AsyncGenerator[httpx.Response]:
        """以流式方式打开远端 `snapshots/<name>` 归档。"""
        target = self._snapshot_url(name)
        async with httpx.AsyncClient(
            auth=self._auth,
            timeout=_TRANSFER_TIMEOUT,
            follow_redirects=False,
            verify=ssl.create_default_context(),
            headers={"Accept-Encoding": "identity"},
        ) as client:
            try:
                async with client.stream("GET", target) as response:
                    if response.status_code == 404:
                        raise BackupError(
                            404, "archive_missing", "Backup file not found."
                        )
                    response.raise_for_status()
                    yield response
            except httpx.HTTPError as exc:
                _log_webdav_failure("download", exc)
                raise BackupError(
                    502, "webdav_error", "Cannot download this backup from WebDAV."
                ) from exc

    def _download_file(self, target: httpx.URL, destination: Path, action: str) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.with_name(f".{destination.name}.part")

        def _get() -> None:
            with (
                self._sync_client(timeout=_TRANSFER_TIMEOUT) as client,
                client.stream(
                    "GET", target, headers={"Accept-Encoding": "identity"}
                ) as response,
            ):
                if response.status_code == 404:
                    raise BackupError(404, "archive_missing", "Remote file not found.")
                response.raise_for_status()
                with temp_path.open("wb") as out:
                    for chunk in response.iter_bytes(_CHUNK_BYTES):
                        out.write(chunk)
            os.replace(temp_path, destination)

        try:
            _with_retry(action, _get)
        except BackupError:
            temp_path.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError) as exc:
            temp_path.unlink(missing_ok=True)
            raise BackupError(
                502, "webdav_error", "Cannot download file from WebDAV."
            ) from exc

    def download_snapshot(self, name: str, destination: Path) -> None:
        """同步流式下载指定快照归档到本地路径（供离线恢复 CLI 使用）。"""
        self._download_file(self._snapshot_url(name), destination, "download_snapshot")

    def download_bundle_archive(
        self, category: str, archive_name: str, destination: Path
    ) -> None:
        """同步流式下载指定实体 `.tar` 归档到本地路径（供离线恢复 CLI 使用）。"""
        if not _is_archive_name(archive_name, suffix=".tar"):
            raise BackupError(404, "archive_missing", "Bundle archive not found.")
        self._download_file(
            self._url(category, archive_name), destination, f"download_{category}"
        )
