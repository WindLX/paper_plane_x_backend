"""独立 PDF 解析 Router（不入库，基于幂等任务异步执行）."""

import asyncio
from pathlib import Path
from typing import Annotated, cast
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
)

from paper_plane_x_backend.schemas.api import PdfParseResponse
from paper_plane_x_backend.schemas.api.pdf_parse import PdfTaskReceipt
from paper_plane_x_backend.services.app_settings import get_app_settings_repo
from paper_plane_x_backend.services.pdf_parser.base import PdfParserError
from paper_plane_x_backend.services.pdf_parser.factory import build_default_pdf_parser
from paper_plane_x_backend.services.pdf_parser.jobs import PdfJobError, PdfJobs

router = APIRouter(prefix="/parse", tags=["parse"])


def get_pdf_jobs(request: Request) -> PdfJobs:
    # Starlette app.state 无静态类型；由应用 lifespan 负责初始化与关闭。
    return cast(PdfJobs, request.app.state.pdf_jobs)


PdfJobsDep = Annotated[PdfJobs, Depends(get_pdf_jobs)]


@router.post("/pdf/tasks", status_code=202, response_model=PdfTaskReceipt)
async def submit_pdf_task(
    response: Response,
    jobs: PdfJobsDep,
    pdf_file: Annotated[UploadFile, File()],
    submission_id: Annotated[UUID, Header(alias="Idempotency-Key")],
    output_md_name: Annotated[str | None, Form()] = None,
) -> PdfTaskReceipt:
    """受理 PDF 上传并返回 202 回执，后台异步执行 MinerU 解析。"""
    source_name = pdf_file.filename or "uploaded.pdf"
    output = output_md_name or f"{Path(source_name).stem}.md"
    # 源文件名和输出名都会用于路径拼接，必须严格限制为 basename。
    if (
        Path(source_name).name != source_name
        or "\\" in source_name
        or not source_name.lower().endswith(".pdf")
        or Path(output).name != output
        or "\\" in output
        or not output.lower().endswith(".md")
    ):
        raise HTTPException(422, "Expected a PDF and a Markdown basename")
    if submission_id.version != 4:
        raise HTTPException(422, "Idempotency-Key must be a UUIDv4")

    parser_type = get_app_settings_repo().get().pdf_parser.type.value
    try:
        job = await jobs.submit(
            submission_id,
            pdf_file.file,
            source_name,
            output,
            build_default_pdf_parser,
            parser_type,
        )
    except PdfJobError as exc:
        raise HTTPException(exc.status_code, exc.message, headers=exc.headers) from exc
    except PdfParserError as exc:
        raise HTTPException(422, exc.message) from exc

    receipt = job.receipt()
    response.headers["Location"] = receipt.status_url
    response.headers["Cache-Control"] = "no-store"
    return receipt


@router.get("/pdf/tasks/{task_id}", response_model=PdfTaskReceipt)
async def get_pdf_task(
    response: Response, jobs: PdfJobsDep, task_id: UUID
) -> PdfTaskReceipt:
    """查询 PPX 本地保存的任务状态，不触发上游请求。"""
    job = jobs.get(task_id)
    if job is None:
        raise HTTPException(404, "PDF task not found or expired")
    response.headers["Cache-Control"] = "no-store"
    return job.receipt()


@router.get("/pdf/tasks/{task_id}/result", response_model=PdfParseResponse)
async def get_pdf_task_result(
    response: Response, jobs: PdfJobsDep, task_id: UUID
) -> PdfParseResponse:
    """下载已完成任务的 Markdown 与内联图片结果。"""
    job = jobs.get(task_id)
    if job is None:
        raise HTTPException(404, "PDF task not found or expired")
    if job.status != "completed":
        raise HTTPException(409, "PDF task has no completed result")
    try:
        result = await asyncio.to_thread(jobs.result, task_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "PDF task result not found or expired") from exc
    response.headers["Cache-Control"] = "no-store"
    return result
