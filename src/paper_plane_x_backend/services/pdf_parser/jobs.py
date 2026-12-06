"""独立 PDF 解析任务管理器（不入库、纯内存追踪，用于避免冷启动长连接超时）."""

import asyncio
import base64
import logging
import mimetypes
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from anyio.to_thread import run_sync

from paper_plane_x_backend.schemas.api.pdf_parse import (
    PdfParseImage,
    PdfParseResponse,
    PdfTaskError,
    PdfTaskReceipt,
    PdfTaskStatus,
)
from paper_plane_x_backend.services.pdf_parser.base import (
    PdfParser,
    PdfParserError,
    PdfParseResult,
)

logger = logging.getLogger(__name__)

# 终态结果在内存中保留 30 分钟，供断线后的客户端凭 task_id 续等与下载。
RETENTION_SECONDS = 30 * 60
MAX_INPUT_BYTES = 512 * 1024 * 1024
_MAX_QUEUED_JOBS = 16
_MAX_CONCURRENT_PARSES = 2


class PdfJobError(Exception):
    """独立 PDF 任务受理/状态错误，直接映射为 HTTP 状态码与机器可读错误码。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers


@dataclass
class PdfJobRecord:
    """内存中的单个 PDF 解析任务状态与结果。"""

    task_id: str
    status: PdfTaskStatus
    output_md_name: str
    updated_at: float = field(default_factory=time.monotonic)
    error: PdfTaskError | None = None
    result: PdfParseResponse | None = None

    def receipt(self, *, base_url: str = "/api/v1/parse/tasks") -> PdfTaskReceipt:
        """构造轻量状态回执；仅在 completed 后给出 result_url。"""
        url = f"{base_url.rstrip('/')}/{self.task_id}"
        return PdfTaskReceipt(
            task_id=self.task_id,
            status=self.status,
            output_md_name=self.output_md_name,
            status_url=url,
            result_url=f"{url}/result" if self.status == "completed" else None,
            error=self.error,
        )


def _build_response(result: PdfParseResult, parser_type: str) -> PdfParseResponse:
    """将解析结果及本地图片编码为 API 下载负载。"""
    images: list[PdfParseImage] = []
    for img_path in result.image_paths:
        try:
            img_bytes = img_path.read_bytes()
        except OSError as exc:
            logger.warning(
                "event=parse.image_read_failed image_path=%s error=%s",
                img_path,
                exc,
            )
            continue
        mime_type, _ = mimetypes.guess_type(img_path.name)
        images.append(
            PdfParseImage(
                name=img_path.name,
                mime_type=mime_type or "image/png",
                base64=base64.b64encode(img_bytes).decode("utf-8"),
            )
        )
    return PdfParseResponse(
        md_content=result.md_content,
        images=images,
        parser_type=parser_type,
    )


def _write_upload(source: BinaryIO, destination: Path) -> None:
    """流式落盘上传文件到临时目录，超限时立即中止。"""
    size = 0
    with destination.open("wb") as target:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            size += len(chunk)
            if size > MAX_INPUT_BYTES:
                raise PdfJobError(
                    413, "upload_too_large", "PDF task upload exceeds 512 MiB"
                )
            target.write(chunk)


class PdfJobs:
    """轻量内存 PDF 解析任务管理器，负责并发限流、后台执行与结果暂存。"""

    def __init__(self) -> None:
        self._tasks: dict[str, PdfJobRecord] = {}
        self._running: set[asyncio.Task[None]] = set()
        self._slots = asyncio.Semaphore(_MAX_CONCURRENT_PARSES)

    def _prune_expired(self) -> None:
        now = time.monotonic()
        expired = [
            task_id
            for task_id, record in self._tasks.items()
            if record.status in ("completed", "failed")
            and now - record.updated_at >= RETENTION_SECONDS
        ]
        for task_id in expired:
            self._tasks.pop(task_id, None)

    def get(self, task_id: str) -> PdfJobRecord | None:
        """读取任务记录；不存在或已过期则返回 None。"""
        self._prune_expired()
        return self._tasks.get(task_id)

    async def stop(self) -> None:
        """取消所有进行中的后台解析任务并等待其清理临时目录。"""
        jobs = tuple(self._running)
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def submit(
        self,
        source: BinaryIO,
        source_name: str,
        output_md_name: str,
        build_parser: Callable[[], PdfParser],
        parser_type: str,
    ) -> PdfJobRecord:
        """受理新 PDF 解析任务并立即返回 202 回执。"""
        self._prune_expired()
        if len(self._running) >= _MAX_QUEUED_JOBS:
            raise PdfJobError(
                503,
                "queue_full",
                "PDF task queue is full",
                headers={"Retry-After": "5"},
            )

        parser = build_parser()
        temp_dir = tempfile.TemporaryDirectory(prefix="ppx-parse-")
        try:
            pdf_path = Path(temp_dir.name) / source_name
            await run_sync(_write_upload, source, pdf_path)
        except BaseException:
            temp_dir.cleanup()
            raise

        record = PdfJobRecord(
            task_id=f"parse-{uuid4().hex[:12]}",
            status="queued",
            output_md_name=output_md_name,
        )
        self._tasks[record.task_id] = record
        task = asyncio.create_task(
            self._run(record, temp_dir, pdf_path, parser, parser_type),
            name=f"pdf-job-{record.task_id}",
        )
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return record

    async def _run(
        self,
        record: PdfJobRecord,
        temp_dir: tempfile.TemporaryDirectory[str],
        pdf_path: Path,
        parser: PdfParser,
        parser_type: str,
    ) -> None:
        def _set_status(
            status: PdfTaskStatus,
            error: PdfTaskError | None = None,
            result: PdfParseResponse | None = None,
        ) -> None:
            record.status = status
            record.error = error
            record.result = result
            record.updated_at = time.monotonic()

        try:
            async with self._slots:
                work_dir = Path(temp_dir.name)
                result = await parser.parse_pdf(
                    pdf_path,
                    record.output_md_name,
                    work_dir,
                    progress=lambda status: _set_status(status),
                )
                response = await run_sync(_build_response, result, parser_type)
                _set_status("completed", result=response)
        except asyncio.CancelledError:
            _set_status(
                "failed",
                error=PdfTaskError(
                    code="backend_interrupted",
                    message="PPX stopped before finishing this PDF task.",
                ),
            )
            raise
        except PdfParserError as exc:
            _set_status(
                "failed",
                error=PdfTaskError(code=exc.code, message=exc.message),
            )
        except Exception:
            logger.exception("event=pdf_task.failed task_id=%s", record.task_id)
            _set_status(
                "failed",
                error=PdfTaskError(
                    code="internal_error",
                    message="PPX could not finish this PDF task.",
                ),
            )
        finally:
            await run_sync(temp_dir.cleanup)


_pdf_jobs_instance: PdfJobs | None = None


def init_pdf_jobs() -> PdfJobs:
    """初始化独立 PDF 解析任务管理器单例。"""
    global _pdf_jobs_instance
    _pdf_jobs_instance = PdfJobs()
    return _pdf_jobs_instance


def get_pdf_jobs_service() -> PdfJobs:
    """获取独立 PDF 解析任务管理器单例。"""
    if _pdf_jobs_instance is None:
        raise RuntimeError("PdfJobs not initialized. Call init_pdf_jobs() first.")
    return _pdf_jobs_instance
