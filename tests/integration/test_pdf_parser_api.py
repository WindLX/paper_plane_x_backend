"""PDF 解析 Router 集成测试."""

import time
from uuid import uuid4

import pytest

from paper_plane_x_backend.api.routers import pdf_parser as pdf_parser_router
from paper_plane_x_backend.services.pdf_parser.base import (
    PdfParserError,
    PdfParseResult,
)

ROUTE = "/api/v1/parse/pdf/tasks"


def test_sync_pdf_route_is_removed(client):
    assert client.post("/api/v1/parse/pdf").status_code == 405
    assert "/api/v1/parse/pdf" not in client.get("/openapi.json").json()["paths"]


@pytest.mark.parametrize(
    "filename,output_name", [("test.txt", None), ("test.pdf", "../result.md")]
)
def test_pdf_tasks_reject_invalid_names(client, filename, output_name):
    response = client.post(
        ROUTE,
        headers={"Idempotency-Key": str(uuid4())},
        files={"pdf_file": (filename, b"%PDF", "application/pdf")},
        data={"output_md_name": output_name} if output_name else None,
    )
    assert response.status_code == 422


def test_pdf_tasks_reject_unconfigured_parser(client, monkeypatch):
    def missing_key():
        raise PdfParserError("Cloud api_key is not configured")

    monkeypatch.setattr(pdf_parser_router, "build_default_pdf_parser", missing_key)
    response = client.post(
        ROUTE,
        headers={"Idempotency-Key": str(uuid4())},
        files={"pdf_file": ("test.pdf", b"%PDF", "application/pdf")},
    )
    assert response.status_code == 422
    assert "api_key" in response.json()["detail"]


def test_pdf_tasks_report_worker_failure(client, monkeypatch):
    class FailingParser:
        async def parse_pdf(self, file_path, output_md_name, save_dir):
            raise PdfParserError("mock failure", code="upstream_timeout")

    monkeypatch.setattr(pdf_parser_router, "build_default_pdf_parser", FailingParser)
    response = client.post(
        ROUTE,
        headers={"Idempotency-Key": str(uuid4())},
        files={"pdf_file": ("test.pdf", b"%PDF", "application/pdf")},
    )
    assert response.status_code == 202
    status_url = response.headers["location"]
    for _ in range(100):
        receipt = client.get(status_url).json()
        if receipt["status"] == "failed":
            break
        time.sleep(0.01)
    assert receipt["status"] == "failed"
    assert receipt["error"]["code"] == "upstream_timeout"
    assert client.get(f"{status_url}/result").status_code == 409


def test_pdf_task_accepts_before_parser_completion_and_deduplicates(
    client, monkeypatch
):
    import asyncio
    import threading
    import time
    from uuid import uuid4

    started = threading.Event()
    release = threading.Event()
    calls = []

    class BlockedParser:
        async def parse_pdf(self, file_path, output_md_name, save_dir):
            calls.append(file_path.read_bytes())
            started.set()
            assert await asyncio.to_thread(release.wait, 5)
            image = save_dir / "example.png"
            image.write_bytes(b"sample image")
            return PdfParseResult(md_content="# async", image_paths=[image])

    monkeypatch.setattr(pdf_parser_router, "build_default_pdf_parser", BlockedParser)
    task_id = str(uuid4())
    route = "/api/v1/parse/pdf/tasks"
    result_route = f"{route}/{task_id}/result"

    def submit(content):
        return client.post(
            route,
            headers={"Idempotency-Key": task_id},
            files={"pdf_file": ("example.pdf", content, "application/pdf")},
        )

    try:
        submitted = submit(b"%PDF")
        assert submitted.status_code == 202
        assert submitted.json()["status"] == "queued"
        assert submitted.headers["location"] == f"{route}/{task_id}"
        assert started.wait(3)
        assert client.get(f"{route}/{task_id}").json()["status"] == "parsing"
        assert client.get(result_route).status_code == 409
        assert submit(b"%PDF").json()["task_id"] == task_id
        assert submit(b"%PDF different").status_code == 409
    finally:
        release.set()
    for _ in range(100):
        if client.get(f"{route}/{task_id}").json()["status"] == "completed":
            break
        time.sleep(0.01)
    result = client.get(result_route).json()
    assert result["md_content"] == "# async"
    assert result["images"][0]["name"] == "example.png"
    assert result["images"][0]["mime_type"] == "image/png"
    assert submitted.json()["output_md_name"] == "example.md"
    assert calls == [b"%PDF"]


async def test_pdf_job_restart_preserves_receipt_without_resubmitting(tmp_path):
    import asyncio
    import io
    from uuid import uuid4

    from paper_plane_x_backend.services.pdf_parser.jobs import PdfJobs

    class BlockedParser:
        async def parse_pdf(self, file_path, output_md_name, save_dir):
            await asyncio.Event().wait()

    task_id = uuid4()
    jobs = PdfJobs(tmp_path)
    await jobs.start()
    await jobs.submit(
        task_id,
        io.BytesIO(b"%PDF"),
        "paper.pdf",
        "paper.md",
        BlockedParser,
        "local_mineru",
    )
    await jobs.stop()
    restarted = PdfJobs(tmp_path)
    await restarted.start()
    try:
        record = restarted.get(task_id)
        assert record is not None
        assert record.status == "failed"
        assert record.error is not None and record.error.code == "backend_interrupted"
        assert not (tmp_path / str(task_id) / "work").exists()
    finally:
        await restarted.stop()
