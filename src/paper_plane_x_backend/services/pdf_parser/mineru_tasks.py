"""本地和云端共用的 MinerU Tasks 协议适配器，不负责 PPX 任务存储。"""

import asyncio
import hashlib
import io
import logging
import re
import zipfile
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote, unquote, urlparse

import httpx
from pydantic import BaseModel, ValidationError

from paper_plane_x_backend.services.pdf_parser.base import (
    PdfParseProgress,
    PdfParserError,
    PdfParseResult,
)

logger = logging.getLogger(__name__)

_TOTAL_TIMEOUT_SECONDS = 1800
_POLL_INTERVAL_SECONDS = 2
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_HTML_IMAGE_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"'][^>]*>", re.IGNORECASE)


class TaskUpload(BaseModel):
    url: str
    headers: dict[str, str]


class TaskError(BaseModel):
    code: str


class TaskFile(BaseModel):
    file_id: str
    status: Literal[
        "waiting-file", "pending", "running", "completed", "failed", "canceled"
    ]
    upload: TaskUpload | None = None
    result_url: str | None = None
    error: TaskError | None = None


class TaskResponse(BaseModel):
    """提交和查询使用同一组字段；批次状态与单文件结果分别检查。"""

    task_id: str
    status: Literal[
        "waiting-file",
        "pending",
        "running",
        "completed",
        "partial",
        "failed",
        "canceled",
    ]
    files: list[TaskFile]


def _extract_referenced_image_names(md_content: str) -> set[str]:
    """从 Markdown 与 HTML <img> 标签中提取被引用的图片文件名。"""
    raw_refs = cast(list[str], _MD_IMAGE_RE.findall(md_content)) + cast(
        list[str], _HTML_IMAGE_RE.findall(md_content)
    )
    references: set[str] = set()
    for raw_ref in raw_refs:
        ref = raw_ref.strip()
        # Markdown 链接可能附带 title（如 `images/a.png "fig"`），只取路径部分。
        if " " in ref:
            ref = ref.split(" ", 1)[0]
        ref = ref.strip("<>'\"")
        name = Path(unquote(urlparse(ref).path)).name
        if name:
            references.add(name)
    return references


class MinerUTasksParser:
    """MinerU Tasks API 适配器：提交 PDF、按需上传字节、轮询状态并解包结果 ZIP。"""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        ocr_mode: Literal["auto", "txt", "ocr"] = "auto",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.ocr_mode = ocr_mode
        self._auth_headers: dict[str, str] = (
            {"Authorization": f"Bearer {api_key}"} if api_key else {}
        )

    def _transfer_link(self, url: str) -> tuple[httpx.URL, dict[str, str]]:
        """校验上传/下载链接安全性：本地限同源，云端允许外部 HTTPS 签名链接但不转发 Token。"""
        base = httpx.URL(self.base_url)
        target = httpx.URL(self.base_url + "/").join(url)
        same_origin = (target.scheme, target.host, target.port) == (
            base.scheme,
            base.host,
            base.port,
        )
        if target.userinfo or (
            not same_origin and (self.api_key is None or target.scheme != "https")
        ):
            raise PdfParserError("MinerU returned an untrusted transfer link")
        return target, self._auth_headers if same_origin else {}

    async def _submit_and_upload(
        self,
        client: httpx.AsyncClient,
        file_path: Path,
        file_bytes: bytes,
    ) -> TaskResponse:
        """向 MinerU 提交单文件解析任务；未命中缓存时上传原始 PDF 字节。"""
        digest = hashlib.sha256(file_bytes).hexdigest()
        response = await client.post(
            f"{self.base_url}/v1/tasks",
            headers=self._auth_headers,
            json={
                "files": [
                    {
                        "file_name": file_path.name,
                        "bytes": len(file_bytes),
                        "sha256sum": digest,
                    }
                ],
                "tier": "standard",
                "ocr_mode": self.ocr_mode,
                "page_range": "all",
                "output_formats": ["default"],
            },
        )
        response.raise_for_status()
        task = TaskResponse.model_validate(response.json())
        if len(task.files) != 1:
            raise PdfParserError("MinerU task did not return exactly one file")
        logger.info("event=mineru.task_submitted task_id=%s", task.task_id)

        file_item = task.files[0]
        # 缓存命中时不会返回 upload；waiting-file 且有 upload 时需先 PUT 字节再进入排队。
        if file_item.status == "waiting-file" and file_item.upload is not None:
            target, auth = self._transfer_link(file_item.upload.url)
            headers = {
                key: value
                for key, value in file_item.upload.headers.items()
                if key.lower() != "authorization"
            }
            upload_resp = await client.put(
                target, content=file_bytes, headers=headers | auth
            )
            upload_resp.raise_for_status()
        return task

    async def _poll_until_done(
        self,
        client: httpx.AsyncClient,
        task: TaskResponse,
        progress: PdfParseProgress | None,
    ) -> str:
        """轮询任务直到进入终态，校验 task_id/file_id 归属后返回结果 ZIP 下载链接。"""
        task_id = task.task_id
        file_id = task.files[0].file_id
        task_url = f"{self.base_url}/v1/tasks/{quote(task_id, safe='')}"

        while task.status in ("waiting-file", "pending", "running"):
            if progress and task.status == "running":
                progress("parsing")
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
            response = await client.get(task_url, headers=self._auth_headers)
            response.raise_for_status()
            task = TaskResponse.model_validate(response.json())

        # 结果必须与提交回执中的 task_id 和 file_id 一致。
        if (
            task.task_id != task_id
            or len(task.files) != 1
            or task.files[0].file_id != file_id
        ):
            raise PdfParserError(
                "MinerU returned a result for a different task or file"
            )
        result = task.files[0]
        if task.status != "completed" or result.status != "completed":
            reason = f": {result.error.code}" if result.error else ""
            raise PdfParserError(
                f"MinerU task {task_id} ended as {task.status}/{result.status}{reason}",
                code=result.error.code if result.error else "parse_failed",
            )
        if result.result_url is None:
            raise PdfParserError(
                f"MinerU task {task_id} is missing the artifact archive"
            )
        return result.result_url

    async def parse_pdf(
        self,
        file_path: Path,
        output_md_name: str,
        save_dir: Path,
        *,
        progress: PdfParseProgress | None = None,
    ) -> PdfParseResult:
        """执行完整的 MinerU 任务生命周期并保存 Markdown 与引用图片。"""
        if not file_path.is_file():
            raise PdfParserError(f"File not found: {file_path}")
        file_bytes = await asyncio.to_thread(file_path.read_bytes)

        submitted = False
        try:
            # 总时限覆盖冷启动、上传、排队、解析与下载；单次 HTTP 超时处理无响应连接。
            async with (
                asyncio.timeout(_TOTAL_TIMEOUT_SECONDS),
                httpx.AsyncClient(timeout=httpx.Timeout(600, connect=15)) as client,
            ):
                if progress:
                    progress("waiting_for_mineru")
                task = await self._submit_and_upload(client, file_path, file_bytes)
                submitted = True
                result_url = await self._poll_until_done(client, task, progress)
                target, auth = self._transfer_link(result_url)
                archive_resp = await client.get(target, headers=auth)
                archive_resp.raise_for_status()
                return await asyncio.to_thread(
                    self._save_artifacts,
                    archive_resp.content,
                    output_md_name,
                    save_dir,
                )
        except TimeoutError as exc:
            raise PdfParserError(
                f"MinerU parsing exceeded {_TOTAL_TIMEOUT_SECONDS} seconds; the remote task may still be running",
                code="upstream_deadline",
            ) from exc
        except httpx.HTTPStatusError as exc:
            # 仅在提交阶段遇到网关不可用时映射为 upstream_unavailable，便于区分上游宕机与任务期错误。
            code = (
                "upstream_unavailable"
                if not submitted and exc.response.status_code in {502, 503, 504}
                else "upstream_http_error"
            )
            raise PdfParserError(
                f"MinerU Tasks API or artifact transfer returned HTTP {exc.response.status_code}",
                code=code,
            ) from exc
        except httpx.TimeoutException as exc:
            raise PdfParserError(
                "Timed out communicating with MinerU", code="upstream_timeout"
            ) from exc
        except (
            httpx.RequestError,
            ValidationError,
            ValueError,
            OSError,
            zipfile.BadZipFile,
        ) as exc:
            raise PdfParserError(
                f"MinerU transport or artifact failure: {type(exc).__name__}"
            ) from exc

    def _save_artifacts(
        self, archive_bytes: bytes, output_md_name: str, save_dir: Path
    ) -> PdfParseResult:
        """从结果 ZIP 提取 markdown.md 及其中引用的图片，并清理目录中多余图片。"""
        if Path(output_md_name).name != output_md_name:
            raise PdfParserError("Markdown filename must not include a directory")
        save_dir.mkdir(parents=True, exist_ok=True)
        image_dir = save_dir / "images"
        image_dir.mkdir(exist_ok=True)

        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            try:
                md_content = archive.read("markdown.md").decode("utf-8")
            except KeyError as exc:
                raise PdfParserError("MinerU archive is missing markdown.md") from exc

            referenced = _extract_referenced_image_names(md_content)
            for name in referenced:
                matches = [
                    item
                    for item in archive.infolist()
                    if not item.is_dir() and Path(item.filename).name == name
                ]
                if len(matches) != 1:
                    raise PdfParserError(
                        f"MinerU archive has missing or ambiguous image: {name}"
                    )
                (image_dir / name).write_bytes(archive.read(matches[0]))

        (save_dir / output_md_name).write_text(md_content, encoding="utf-8")

        # 若 save_dir 复用了旧目录，清理不再被引用的残留图片。
        removed_count = 0
        for candidate in image_dir.iterdir():
            if candidate.is_file() and candidate.name not in referenced:
                candidate.unlink(missing_ok=True)
                removed_count += 1
        if removed_count:
            logger.info(
                "event=mineru.images_pruned removed_count=%s image_dir=%s",
                removed_count,
                image_dir,
            )

        image_paths = [
            image_dir / name
            for name in sorted(referenced)
            if (image_dir / name).is_file()
        ]
        return PdfParseResult(md_content=md_content, image_paths=image_paths)
