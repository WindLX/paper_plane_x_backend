"""单实例 WebDAV 增量备份编排器：停写采集清单 → 并发增量上传论文 tar → 上传轻量快照包。"""

import asyncio
import logging
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from anyio.to_thread import run_sync
from pydantic import ValidationError

from paper_plane_x_backend.schemas.api.backup import BackupJob
from paper_plane_x_backend.services.app_settings import AppSettingsRepository
from paper_plane_x_backend.services.backup.snapshot import (
    ManifestBundleEntry,
    SnapshotError,
    capture_snapshot,
)
from paper_plane_x_backend.services.backup.webdav import (
    BackupCanceled,
    BackupError,
    WebDavClient,
)
from paper_plane_x_backend.services.data_process_tasks.ws_manager import (
    get_data_process_ws_manager,
)
from paper_plane_x_backend.services.database import Database
from paper_plane_x_backend.services.write_gate import WriteGate, write_gate

logger = logging.getLogger(__name__)
_WS_PROGRESS_INTERVAL_SECONDS = 0.15


def _make_workspace(root: Path) -> Path:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=root))


def _pack_snapshot(snapshot_dir: Path, archive: Path) -> int:
    with tarfile.open(archive, "x:gz", compresslevel=1) as output:
        for path in sorted(p for p in snapshot_dir.rglob("*") if p.is_file()):
            output.add(path, arcname=str(path.relative_to(snapshot_dir)))
    return archive.stat().st_size


def _pack_paper_tar(paper_dir: Path, archive: Path) -> None:
    with tarfile.open(archive, "x") as output:
        for path in sorted(p for p in paper_dir.rglob("*") if p.is_file()):
            output.add(path, arcname=str(path.relative_to(paper_dir)))


class BackupManager:
    """管理同一实例下串行执行的增量 WebDAV 备份任务与本地暂存工作区。"""

    def __init__(
        self,
        data_dir: Path,
        projects_root: Path,
        *,
        gate: WriteGate = write_gate,
    ) -> None:
        self.data_dir = data_dir
        self.projects_root = projects_root
        self.staging_root = data_dir / ".backup-work"
        self.index_path = data_dir / ".backup-index.json"
        self.gate = gate
        self.job: BackupJob | None = None
        self.task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_ws_emit = 0.0
        self._progress_lock = threading.Lock()
        self._cancel_event = threading.Event()

    def _set_job(self, job: BackupJob, *, force_ws: bool = True) -> None:
        self.job = job
        now = time.monotonic()
        if force_ws or now - self._last_ws_emit >= _WS_PROGRESS_INTERVAL_SECONDS:
            self._last_ws_emit = now
            get_data_process_ws_manager().schedule_backup_update(job, self._loop)

    def start(
        self,
        client: WebDavClient,
        db: Database,
        app_settings: AppSettingsRepository,
    ) -> BackupJob:
        """抢占停写窗口并启动后台增量备份任务；若已有写入或备份在进行则返回 409。"""
        if (
            self.task is not None and not self.task.done()
        ) or not self.gate.begin_snapshot():
            raise BackupError(
                409,
                "backup_busy",
                "Data is being written or another backup is running. Try again shortly.",
            )
        self._loop = asyncio.get_running_loop()
        self._cancel_event.clear()
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        filename = f"ppx-{timestamp}-{uuid4().hex[:8]}.tar.gz"
        job = BackupJob(phase="capturing", filename=filename)
        self._set_job(job)
        logger.info("event=backup.started filename=%s", filename)
        self.task = asyncio.create_task(
            self._run(client, db, app_settings, filename),
            name=f"backup-{filename}",
        )
        return job

    def cancel(self) -> BackupJob:
        """请求取消当前正在运行的备份任务。"""
        if self.task is None or self.task.done() or self.job is None:
            raise BackupError(
                409, "no_active_backup", "No backup is currently running."
            )
        self._cancel_event.set()
        self.task.cancel()
        logger.info("event=backup.cancel_requested filename=%s", self.job.filename)
        return self.job

    async def stop(self) -> None:
        """取消并等待进行中的备份任务收尾，供应用 lifespan 停机时调用。"""
        task = self.task
        if task is None:
            return
        self._cancel_event.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.task = None

    def _fail(self, filename: str, code: str, message: str) -> None:
        logger.warning("event=backup.failed filename=%s code=%s", filename, code)
        self._set_job(
            BackupJob(phase="failed", filename=filename, error_code=code, error=message)
        )

    def _upload_missing_bundles(
        self,
        client: WebDavClient,
        bundles_stage_dir: Path,
        tar_work_dir: Path,
        bundles: list[ManifestBundleEntry],
        concurrency: int,
        filename: str,
    ) -> tuple[int, int]:
        categories = sorted({entry.category for entry in bundles})
        existing_by_cat: dict[str, set[str]] = {}
        for category in categories:
            client.ensure_dir(category)
            existing_by_cat[category] = client.list_bundle_archives(category)

        missing = [
            entry
            for entry in bundles
            if entry.archive_name not in existing_by_cat.get(entry.category, set())
        ]
        skipped = len(bundles) - len(missing)
        total_files = len(missing)
        total_bytes = sum(entry.size for entry in missing)
        self._set_job(
            BackupJob(
                phase="uploading_files",
                filename=filename,
                processed_files=0,
                total_files=total_files,
                skipped_files=skipped,
                bytes_done=0,
                bytes_total=total_bytes,
            )
        )
        if not missing:
            return 0, skipped

        tar_work_dir.mkdir(parents=True, exist_ok=True)
        done_files = 0
        done_bytes = 0

        def _on_chunk(delta: int) -> None:
            nonlocal done_bytes
            with self._progress_lock:
                done_bytes = max(0, done_bytes + delta)
                self._set_job(
                    BackupJob(
                        phase="uploading_files",
                        filename=filename,
                        processed_files=done_files,
                        total_files=total_files,
                        skipped_files=skipped,
                        bytes_done=done_bytes,
                        bytes_total=total_bytes,
                    ),
                    force_ws=False,
                )

        def _upload_one(entry: ManifestBundleEntry) -> None:
            nonlocal done_files
            if self._cancel_event.is_set():
                raise BackupCanceled()
            tar_path = tar_work_dir / f"{entry.category}-{entry.archive_name}"
            try:
                _pack_paper_tar(
                    bundles_stage_dir / entry.category / entry.entity_id, tar_path
                )
                client.upload_bundle_archive(
                    entry.category,
                    entry.archive_name,
                    tar_path,
                    on_chunk=_on_chunk,
                    should_cancel=self._cancel_event.is_set,
                )
            finally:
                tar_path.unlink(missing_ok=True)
            with self._progress_lock:
                done_files += 1
                self._set_job(
                    BackupJob(
                        phase="uploading_files",
                        filename=filename,
                        processed_files=done_files,
                        total_files=total_files,
                        skipped_files=skipped,
                        bytes_done=done_bytes,
                        bytes_total=total_bytes,
                    ),
                    force_ws=done_files == total_files,
                )

        workers = max(1, min(concurrency, total_files))
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [pool.submit(_upload_one, entry) for entry in missing]
            for future in as_completed(futures):
                future.result()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        return total_files, skipped

    async def _run(
        self,
        client: WebDavClient,
        db: Database,
        app_settings: AppSettingsRepository,
        filename: str,
    ) -> None:
        work: Path | None = None
        keep_archive = False
        try:
            # 1. 停写窗口内仅备份 SQLite、复制配置与项目，并硬链接固定论文目录。
            try:
                work = await run_sync(_make_workspace, self.staging_root)
                captured = await run_sync(
                    lambda: capture_snapshot(
                        db,
                        app_settings,
                        self.projects_root,
                        work,
                        index_path=self.index_path,
                    )
                )
            finally:
                self.gate.end_snapshot()

            concurrency = app_settings.get_backup().concurrency
            logger.info(
                "event=backup.snapshot_captured filename=%s bundles=%s",
                filename,
                len(captured.manifest.bundles),
            )

            # 2. 按实体目录并发增量上传缺失的 .tar（已存在的论文/项目直接跳过）。
            uploaded_count, skipped_count = await run_sync(
                self._upload_missing_bundles,
                client,
                captured.bundles_stage_dir,
                work / "tars",
                captured.manifest.bundles,
                concurrency,
                filename,
            )
            await run_sync(shutil.rmtree, captured.bundles_stage_dir)

            # 3. 打包并上传轻量快照包（仅含 app.db + app_settings.toml + manifest.json）。
            archive = work / filename
            archive_size = await run_sync(
                _pack_snapshot, captured.snapshot_dir, archive
            )
            await run_sync(shutil.rmtree, captured.snapshot_dir)

            self._set_job(
                BackupJob(
                    phase="uploading_snapshot",
                    filename=filename,
                    processed_files=uploaded_count,
                    total_files=uploaded_count,
                    skipped_files=skipped_count,
                    bytes_done=0,
                    bytes_total=archive_size,
                )
            )

            def _on_snapshot_progress(sent: int, total: int) -> None:
                self._set_job(
                    BackupJob(
                        phase="uploading_snapshot",
                        filename=filename,
                        processed_files=uploaded_count,
                        total_files=uploaded_count,
                        skipped_files=skipped_count,
                        bytes_done=sent,
                        bytes_total=total,
                    ),
                    force_ws=sent >= total,
                )

            keep_archive = True
            await run_sync(
                lambda: client.publish_snapshot(
                    archive,
                    on_progress=_on_snapshot_progress,
                    should_cancel=self._cancel_event.is_set,
                )
            )
            keep_archive = False

            self._set_job(
                BackupJob(
                    phase="completed",
                    filename=filename,
                    processed_files=uploaded_count,
                    total_files=uploaded_count,
                    skipped_files=skipped_count,
                    bytes_done=archive_size,
                    bytes_total=archive_size,
                )
            )
            logger.info(
                "event=backup.completed filename=%s uploaded_papers=%s skipped_papers=%s snapshot_bytes=%s",
                filename,
                uploaded_count,
                skipped_count,
                archive_size,
            )
        except BackupCanceled:
            keep_archive = False
            logger.info("event=backup.canceled filename=%s", filename)
            self._set_job(BackupJob(phase="canceled", filename=filename))
        except SnapshotError as exc:
            self._fail(filename, "snapshot_error", str(exc))
        except BackupError as exc:
            self._fail(
                filename,
                exc.code,
                "Upload failed. A local snapshot copy was kept on the server."
                if keep_archive
                else "WebDAV sync failed. Check the connection and retry.",
            )
        except asyncio.CancelledError:
            keep_archive = False
            if self._cancel_event.is_set():
                logger.info("event=backup.canceled filename=%s", filename)
                self._set_job(BackupJob(phase="canceled", filename=filename))
            else:
                self._fail(
                    filename, "interrupted", "Backup was interrupted before completion."
                )
            raise
        except (OSError, sqlite3.Error, tarfile.TarError, ValidationError):
            self._fail(
                filename,
                "local_error",
                "Could not read the backup sources or write the local archive.",
            )
        except Exception:
            logger.exception(
                "event=backup.failed phase=unexpected filename=%s", filename
            )
            self._fail(
                filename,
                "internal_error",
                "Backup failed due to an unexpected internal error.",
            )
        finally:
            if work is not None:
                if keep_archive:
                    logger.warning(
                        "event=backup.local_archive_retained path=%s", work / filename
                    )
                else:
                    try:
                        await run_sync(shutil.rmtree, work)
                    except OSError:
                        logger.warning("event=backup.cleanup_failed path=%s", work)


_backup_manager_instance: BackupManager | None = None


def init_backup_manager(
    data_dir: Path,
    projects_root: Path,
    *,
    gate: WriteGate = write_gate,
) -> BackupManager:
    """初始化 WebDAV 备份管理器单例。"""
    global _backup_manager_instance
    _backup_manager_instance = BackupManager(data_dir, projects_root, gate=gate)
    return _backup_manager_instance


def get_backup_manager_service() -> BackupManager:
    """获取 WebDAV 备份管理器单例。"""
    if _backup_manager_instance is None:
        raise RuntimeError(
            "BackupManager not initialized. Call init_backup_manager() first."
        )
    return _backup_manager_instance
