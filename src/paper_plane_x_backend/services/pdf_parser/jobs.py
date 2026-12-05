"""独立 PDF 解析任务管理器（不入库，生命周期独立于 HTTP 连接）。

目录布局：
- `<root>/.owner.lock`：进程级互斥锁，防止多实例并发恢复同一任务目录。
- `<root>/<task_id>/receipt.json`：任务状态与幂等指纹（不暴露给客户端的敏感字段除外）。
- `<root>/<task_id>/work/`：执行期间暂存的输入 PDF 与中间产物，终态后清理。
- `<root>/<task_id>/result.json`：仅在 `completed` 前落盘，供保留期内下载。
"""

import asyncio
import base64
import fcntl
import hashlib
import logging
import mimetypes
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from pydantic import BaseModel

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
from paper_plane_x_backend.services.pdf_parser.mineru_tasks import MinerUTasksParser

logger = logging.getLogger(__name__)

# 终态记录保留 24 小时，客户端断线后仍可凭 task_id 查询与下载。
RETENTION_SECONDS = 24 * 3600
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


class PdfJobRecord(BaseModel):
    """磁盘持久化的任务记录；对外回执不暴露源文件名或内容指纹。"""

    task_id: UUID
    status: PdfTaskStatus
    output_md_name: str
    source_name: str
    fingerprint: str
    updated_at: float
    error: PdfTaskError | None = None

    def receipt(self) -> PdfTaskReceipt:
        """构造轻量状态回执；仅在 completed 后给出 result_url。"""
        url = f"/api/v1/parse/pdf/tasks/{self.task_id}"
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


class PdfJobs:
    """单进程独占的任务目录管理器，负责受理去重、并发限流、执行与过期回收。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._running: set[asyncio.Task[None]] = set()
        # 受理锁与解析信号量分离：上游解析慢不应阻塞新任务查重或状态查询。
        self._slots = asyncio.Semaphore(_MAX_CONCURRENT_PARSES)
        self._admission = asyncio.Lock()
        self._collector: asyncio.Task[None] | None = None
        self._owner: BinaryIO | None = None

    async def start(self) -> None:
        """获取目录独占锁、恢复残留未完成任务，并启动定期清理协程。"""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        owner = (self.root / ".owner.lock").open("a+b")
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._collect(recover=True)
        except BaseException:
            owner.close()
            raise
        self._owner = owner
        self._collector = asyncio.create_task(self._collect_periodically())

    async def stop(self) -> None:
        """取消所有进行中的后台任务，标记中断状态后释放目录锁。"""
        async with self._admission:
            jobs = tuple(self._running)
            for job in jobs:
                job.cancel()
        if self._collector:
            self._collector.cancel()
            await asyncio.gather(self._collector, return_exceptions=True)
        try:
            await asyncio.gather(*jobs, return_exceptions=True)
        finally:
            if self._owner:
                try:
                    # 尚未进入协程体的任务也可能已写入回执，停机前统一收尾。
                    self._collect(recover=True)
                finally:
                    self._owner.close()
                    self._owner = None

    async def _collect_periodically(self) -> None:
        while True:
            await asyncio.sleep(300)
            self._collect()

    def _collect(self, *, recover: bool = False) -> None:
        """清理过期终态目录；仅在启动恢复和停机时将未完成任务标记为中断。"""
        for directory in self.root.iterdir():
            if (
                recover
                and directory.name.startswith(".admission-")
                and directory.is_dir()
            ):
                shutil.rmtree(directory)
                continue
            try:
                identifier = UUID(directory.name)
            except ValueError:
                continue
            record = self.get(identifier)
            if record is None:
                continue
            if record.status in ("completed", "failed"):
                if time.time() - record.updated_at >= RETENTION_SECONDS:
                    shutil.rmtree(directory)
            elif recover:
                self._interrupt(record)

    def get(self, task_id: UUID) -> PdfJobRecord | None:
        """读取任务回执；不存在则返回 None。"""
        path = self.root / str(task_id) / "receipt.json"
        try:
            return PdfJobRecord.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return None

    def result(self, task_id: UUID) -> PdfParseResponse:
        """读取已完成任务的结果 JSON。"""
        return PdfParseResponse.model_validate_json(
            (self.root / str(task_id) / "result.json").read_bytes()
        )

    @staticmethod
    def _write_receipt(directory: Path, record: PdfJobRecord) -> None:
        # 原子替换，确保并发轮询只会读到完整的旧回执或新回执。
        temporary = directory / ".receipt.json"
        temporary.write_text(record.model_dump_json(), encoding="utf-8")
        temporary.replace(directory / "receipt.json")

    def _update(
        self,
        record: PdfJobRecord,
        status: PdfTaskStatus,
        error: PdfTaskError | None = None,
    ) -> None:
        if record.status == status and error is None:
            return
        record.status = status
        record.error = error
        record.updated_at = time.time()
        self._write_receipt(self.root / str(record.task_id), record)

    def _interrupt(self, record: PdfJobRecord) -> None:
        # 上游 MinerU 可能已开始执行，不自动重提以避免重复计费或重复解析。
        self._update(
            record,
            "failed",
            PdfTaskError(
                code="backend_interrupted",
                message="PPX restarted before recording a result. Upstream work may have started; PPX did not resubmit it.",
            ),
        )
        directory = self.root / str(record.task_id)
        shutil.rmtree(directory / "work", ignore_errors=True)
        (directory / "result.json").unlink(missing_ok=True)

    @staticmethod
    def _stage_upload(source: BinaryIO, destination: Path) -> str:
        """流式落盘上传文件并同步计算 SHA-256 指纹，超限时立即中止。"""
        size = 0
        digest = hashlib.sha256()
        with destination.open("wb") as target:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                size += len(chunk)
                if size > MAX_INPUT_BYTES:
                    raise PdfJobError(
                        413, "upload_too_large", "PDF task upload exceeds 512 MiB"
                    )
                digest.update(chunk)
                target.write(chunk)
        return digest.hexdigest()

    async def submit(
        self,
        task_id: UUID,
        source: BinaryIO,
        source_name: str,
        output_md_name: str,
        build_parser: Callable[[], PdfParser],
        parser_type: str,
    ) -> PdfJobRecord:
        """幂等受理新任务：同 ID 同内容返回原记录，同 ID 异内容抛 409 冲突。"""
        async with self._admission:
            current = self.get(task_id)
            if current is None and len(self._running) >= _MAX_QUEUED_JOBS:
                raise PdfJobError(
                    503,
                    "queue_full",
                    "PDF task queue is full",
                    headers={"Retry-After": "5"},
                )

            with tempfile.TemporaryDirectory(
                prefix=".admission-", dir=self.root
            ) as temp:
                directory = Path(temp) / str(task_id)
                work = directory / "work"
                work.mkdir(parents=True)
                stage_task = asyncio.create_task(
                    asyncio.to_thread(self._stage_upload, source, work / source_name)
                )
                try:
                    fingerprint = await asyncio.shield(stage_task)
                except asyncio.CancelledError:
                    # 等待复制线程退出后再清理临时目录，避免竞态删除。
                    await asyncio.gather(stage_task, return_exceptions=True)
                    raise

                if current is not None:
                    if (
                        current.fingerprint,
                        current.source_name,
                        current.output_md_name,
                    ) != (fingerprint, source_name, output_md_name):
                        raise PdfJobError(
                            409,
                            "task_conflict",
                            "Submission ID already used for different input",
                        )
                    return current

                parser = build_parser()
                record = PdfJobRecord(
                    task_id=task_id,
                    status="queued",
                    output_md_name=output_md_name,
                    source_name=source_name,
                    fingerprint=fingerprint,
                    updated_at=time.time(),
                )
                self._write_receipt(directory, record)
                # 输入与初始回执齐备后再原子发布目录，确保客户端拿到 202 时任务已可查询。
                directory.rename(self.root / str(task_id))

            task = asyncio.create_task(self._run(record, parser, parser_type))
            self._running.add(task)
            task.add_done_callback(self._running.discard)
            return record.model_copy()

    async def _run(
        self, record: PdfJobRecord, parser: PdfParser, parser_type: str
    ) -> None:
        directory = self.root / str(record.task_id)
        work = directory / "work"
        try:
            async with self._slots:
                arguments = (work / record.source_name, record.output_md_name, work)
                # 仅 MinerUTasksParser 报告上游排队/解析细粒度状态；普通 PdfParser 沿用 3 参契约。
                if isinstance(parser, MinerUTasksParser):
                    result = await parser.parse_pdf(
                        *arguments, progress=lambda status: self._update(record, status)
                    )
                else:
                    self._update(record, "parsing")
                    result = await parser.parse_pdf(*arguments)
                response = await asyncio.to_thread(_build_response, result, parser_type)
                (directory / "result.json").write_text(
                    response.model_dump_json(), encoding="utf-8"
                )
                # completed 代表结果已可下载，必须晚于 result.json 落盘。
                self._update(record, "completed")
        except asyncio.CancelledError:
            self._interrupt(record)
            raise
        except PdfParserError as exc:
            self._update(
                record, "failed", PdfTaskError(code=exc.code, message=exc.message)
            )
        except Exception:
            logger.exception("event=pdf_task.failed task_id=%s", record.task_id)
            self._update(
                record,
                "failed",
                PdfTaskError(
                    code="internal_error", message="PPX could not finish this PDF task."
                ),
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)
