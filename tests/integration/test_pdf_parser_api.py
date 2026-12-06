"""PDF 解析 Router 集成测试."""

import asyncio
import threading
import time

import pytest

from paper_plane_x_backend.api.routers import pdf_parser as pdf_parser_router
from paper_plane_x_backend.services.pdf_parser.base import (
    PdfParserError,
    PdfParseResult,
)

ROUTE = "/api/v1/parse/tasks"


def test_sync_pdf_route_is_removed(client):
    assert client.post("/api/v1/parse/pdf").status_code == 405
    assert "/api/v1/parse/pdf" not in client.get("/openapi.json").json()["paths"]


@pytest.mark.parametrize(
    "filename,output_name", [("test.txt", None), ("test.pdf", "../result.md")]
)
def test_pdf_tasks_reject_invalid_names(client, filename, output_name):
    response = client.post(
        ROUTE,
        files={"pdf_file": (filename, b"%PDF", "application/pdf")},
        data={"output_md_name": output_name} if output_name else None,
    )
    assert response.status_code == 422


def test_pdf_tasks_reject_unconfigured_parser(client, monkeypatch):
    def missing_key(_settings):
        raise PdfParserError("Cloud api_key is not configured")

    monkeypatch.setattr(pdf_parser_router, "create_pdf_parser", missing_key)
    response = client.post(
        ROUTE,
        files={"pdf_file": ("test.pdf", b"%PDF", "application/pdf")},
    )
    assert response.status_code == 422
    assert "api_key" in response.json()["detail"]


def test_pdf_tasks_report_worker_failure(client, monkeypatch):
    class FailingParser:
        async def parse_pdf(
            self, file_path, output_md_name, save_dir, *, progress=None
        ):
            raise PdfParserError("mock failure", code="upstream_timeout")

    monkeypatch.setattr(
        pdf_parser_router, "create_pdf_parser", lambda _settings: FailingParser()
    )
    response = client.post(
        ROUTE,
        files={"pdf_file": ("test.pdf", b"%PDF", "application/pdf")},
    )
    assert response.status_code == 202
    status_url = response.headers["location"]
    receipt = {}
    for _ in range(100):
        receipt = client.get(status_url).json()
        if receipt["status"] == "failed":
            break
        time.sleep(0.01)
    assert receipt["status"] == "failed"
    assert receipt["error"]["code"] == "upstream_timeout"
    assert client.get(f"{status_url}/result").status_code == 409


def test_pdf_task_accepts_before_parser_completion_and_returns_result(
    client, monkeypatch
):
    started = threading.Event()
    release = threading.Event()
    calls: list[bytes] = []

    class BlockedParser:
        async def parse_pdf(
            self, file_path, output_md_name, save_dir, *, progress=None
        ):
            if progress is not None:
                progress("parsing")
            calls.append(file_path.read_bytes())
            started.set()
            assert await asyncio.to_thread(release.wait, 5)
            image = save_dir / "example.png"
            image.write_bytes(b"sample image")
            return PdfParseResult(md_content="# async", image_paths=[image])

    monkeypatch.setattr(
        pdf_parser_router, "create_pdf_parser", lambda _settings: BlockedParser()
    )

    try:
        submitted = client.post(
            ROUTE,
            files={"pdf_file": ("example.pdf", b"%PDF", "application/pdf")},
        )
        assert submitted.status_code == 202
        payload = submitted.json()
        task_id = payload["task_id"]
        assert task_id.startswith("parse-")
        assert payload["status"] == "queued"
        assert submitted.headers["location"] == f"{ROUTE}/{task_id}"
        assert started.wait(3)
        assert client.get(f"{ROUTE}/{task_id}").json()["status"] == "parsing"
        assert client.get(f"{ROUTE}/{task_id}/result").status_code == 409
    finally:
        release.set()

    for _ in range(100):
        if client.get(f"{ROUTE}/{task_id}").json()["status"] == "completed":
            break
        time.sleep(0.01)

    result = client.get(f"{ROUTE}/{task_id}/result").json()
    assert result["md_content"] == "# async"
    assert result["images"][0]["name"] == "example.png"
    assert result["images"][0]["mime_type"] == "image/png"
    assert payload["output_md_name"] == "example.md"
    assert calls == [b"%PDF"]


def test_pdf_task_not_found_returns_404(client):
    assert client.get(f"{ROUTE}/parse-missing").status_code == 404
    assert client.get(f"{ROUTE}/parse-missing/result").status_code == 404
