"""独立 PDF 解析路由（不入库，异步提交并轮询结果）."""

import logging
from pathlib import Path
from typing import Annotated, NoReturn

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Response,
    UploadFile,
    status,
)

from paper_plane_x_backend.api.dependencies import AppSettingsDep, PdfJobsDep
from paper_plane_x_backend.schemas.api import PdfParseResponse, PdfTaskReceipt
from paper_plane_x_backend.services.pdf_parser.base import PdfParserError
from paper_plane_x_backend.services.pdf_parser.factory import create_pdf_parser
from paper_plane_x_backend.services.pdf_parser.jobs import PdfJobError

router = APIRouter(prefix="/parse", tags=["parse"])
logger = logging.getLogger(__name__)

_TASKS_BASE_URL = "/api/v1/parse/tasks"


def _raise_pdf_job_error(exc: PdfJobError) -> NoReturn:
    logger.warning(
        "event=pdf_task.error status=%s code=%s message=%s",
        exc.status_code,
        exc.code,
        exc.message,
    )
    raise HTTPException(
        status_code=exc.status_code,
        detail=exc.message,
        headers=exc.headers,
    ) from exc


@router.post(
    "/tasks",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=PdfTaskReceipt,
    summary="提交独立 PDF 解析任务",
    responses={
        413: {"description": "上传文件超过大小限制"},
        422: {"description": "文件名或解析器配置非法"},
        503: {"description": "PDF 解析队列已满"},
    },
)
async def submit_pdf_task(
    response: Response,
    jobs: PdfJobsDep,
    app_settings: AppSettingsDep,
    pdf_file: Annotated[UploadFile, File()],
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
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Expected a PDF and a Markdown basename",
        )

    try:
        current_settings = app_settings.get()
        parser_type = current_settings.pdf_parser.type.value
        job = await jobs.submit(
            pdf_file.file,
            source_name,
            output,
            lambda: create_pdf_parser(current_settings),
            parser_type,
        )
    except PdfJobError as exc:
        _raise_pdf_job_error(exc)
    except PdfParserError as exc:
        logger.warning(
            "event=pdf_task.parser_config_error code=%s message=%s",
            exc.code,
            exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.message,
        ) from exc

    logger.info(
        "event=pdf_task.submitted task_id=%s parser_type=%s",
        job.task_id,
        parser_type,
    )
    receipt = job.receipt(base_url=_TASKS_BASE_URL)
    response.headers["Location"] = receipt.status_url
    response.headers["Cache-Control"] = "no-store"
    return receipt


@router.get(
    "/tasks/{task_id}",
    response_model=PdfTaskReceipt,
    summary="查询独立 PDF 解析任务状态",
    responses={404: {"description": "PDF 任务不存在或已过期"}},
)
def get_pdf_task(
    response: Response,
    jobs: PdfJobsDep,
    task_id: str,
) -> PdfTaskReceipt:
    """查询 PPX 内存中保存的任务状态，不触发上游请求。"""
    logger.debug("event=pdf_task.status_get_request_received task_id=%s", task_id)
    job = jobs.get(task_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="PDF task not found or expired",
        )
    response.headers["Cache-Control"] = "no-store"
    return job.receipt(base_url=_TASKS_BASE_URL)


@router.get(
    "/tasks/{task_id}/result",
    response_model=PdfParseResponse,
    summary="下载独立 PDF 解析任务结果",
    responses={
        404: {"description": "PDF 任务或结果不存在"},
        409: {"description": "PDF 任务尚未完成"},
    },
)
def get_pdf_task_result(
    response: Response,
    jobs: PdfJobsDep,
    task_id: str,
) -> PdfParseResponse:
    """下载已完成任务的 Markdown 与内联图片结果。"""
    logger.debug("event=pdf_task.result_get_request_received task_id=%s", task_id)
    job = jobs.get(task_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="PDF task not found or expired",
        )
    if job.status != "completed" or job.result is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="PDF task has no completed result",
        )
    response.headers["Cache-Control"] = "no-store"
    return job.result
