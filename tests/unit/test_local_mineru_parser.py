"""MinerU V1 contract tests without network or model dependencies."""

import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from paper_plane_x_backend.services.pdf_parser import mineru_tasks
from paper_plane_x_backend.services.pdf_parser.base import PdfParserError
from paper_plane_x_backend.services.pdf_parser.local_mineru import LocalMinerUParser


def archive_bytes(md_content: str = "# Paper\n![figure](images/fig.png)") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("markdown.md", md_content)
        archive.writestr("images/fig.png", b"image")
        archive.writestr("../outside.txt", b"unsafe")
    return buffer.getvalue()


@pytest.mark.parametrize("cached", [False, True])
async def test_v1_upload_poll_download_all_pages(tmp_path, monkeypatch, cached):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-test")
    calls = []
    phases = []
    polls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/tasks":
            payload = json.loads(request.content)
            assert payload["files"][0]["bytes"] == len(pdf.read_bytes())
            assert payload["page_range"] == "all"
            assert payload["tier"] == "standard"
            assert payload["output_formats"] == ["default"]
            file = {
                "file_id": "file-1",
                "status": "pending" if cached else "waiting-file",
            }
            if not cached:
                file["upload"] = {
                    "url": "/v1/tasks/task-1/uploads/file-1",
                    "headers": {"X-Upload": "1"},
                }
            return httpx.Response(
                202,
                json={"task_id": "task-1", "status": file["status"], "files": [file]},
            )
        if request.method == "PUT":
            assert request.content == pdf.read_bytes()
            assert request.headers["X-Upload"] == "1"
            return httpx.Response(200)
        if request.url.path == "/v1/tasks/task-1":
            polls += 1
            if polls == 1:
                return httpx.Response(
                    200,
                    json={
                        "task_id": "task-1",
                        "status": "running",
                        "files": [{"file_id": "file-1", "status": "running"}],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "task_id": "task-1",
                    "status": "completed",
                    "files": [
                        {
                            "file_id": "file-1",
                            "status": "completed",
                            "result_url": "/v1/files/file-1/content",
                        }
                    ],
                },
            )
        if request.url.path == "/v1/files/file-1/content":
            return httpx.Response(200, content=archive_bytes())
        raise AssertionError(str(request.url))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        mineru_tasks.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    result = await LocalMinerUParser("http://mineru").parse_pdf(
        pdf, "paper.md", tmp_path / "out", progress=phases.append
    )
    assert phases == ["waiting_for_mineru", "parsing"]
    assert result.md_content.startswith("# Paper")
    assert result.image_paths == [tmp_path / "out/images/fig.png"]
    assert result.image_paths[0].read_bytes() == b"image"
    assert not (tmp_path / "outside.txt").exists()
    assert (("PUT", "/v1/tasks/task-1/uploads/file-1") in calls) is (not cached)
    assert ("GET", "/v1/files/file-1/content") in calls


@pytest.mark.parametrize("status", ["failed", "partial", "canceled"])
async def test_job_terminal_errors_are_not_success(tmp_path, monkeypatch, status):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")

    def handle(request):
        return httpx.Response(
            200,
            json={
                "task_id": "task",
                "status": status,
                "files": [
                    {
                        "file_id": "file",
                        "status": "failed",
                        "error": {
                            "code": "parse_error",
                            "message": "private document body",
                        },
                    }
                ],
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        mineru_tasks.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    with pytest.raises(PdfParserError, match=status) as error:
        await LocalMinerUParser("http://mineru").parse_pdf(pdf, "paper.md", tmp_path)
    assert "private document body" not in str(error.value)


async def test_invalid_protocol_and_http_errors(tmp_path, monkeypatch):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    real_client = httpx.AsyncClient
    for response, message in [
        (httpx.Response(404), "HTTP 404"),
        (httpx.Response(200, json={}), "ValidationError"),
    ]:
        monkeypatch.setattr(
            mineru_tasks.httpx,
            "AsyncClient",
            lambda **kw: real_client(
                transport=httpx.MockTransport(lambda req: response), **kw
            ),
        )
        with pytest.raises(PdfParserError, match=message):
            await LocalMinerUParser("http://mineru").parse_pdf(
                pdf, "paper.md", tmp_path
            )


def test_missing_images_fail_before_publishing_markdown(tmp_path: Path):
    parser = LocalMinerUParser("http://mineru")
    with pytest.raises(PdfParserError, match="missing or ambiguous"):
        parser._save_artifacts(
            archive_bytes("![x](images/missing.png)"), "paper.md", tmp_path
        )
    assert not (tmp_path / "paper.md").exists()


async def test_overall_deadline_reports_remote_job_may_still_run(tmp_path, monkeypatch):
    import asyncio

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    original_timeout = asyncio.timeout
    real_client = httpx.AsyncClient

    async def handle(request):
        await asyncio.sleep(0.1)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        mineru_tasks.asyncio, "timeout", lambda seconds: original_timeout(0.01)
    )
    monkeypatch.setattr(
        mineru_tasks.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    with pytest.raises(PdfParserError, match="remote task may still be running"):
        await LocalMinerUParser("http://mineru").parse_pdf(pdf, "paper.md", tmp_path)


async def test_upload_target_must_stay_on_local_service(tmp_path, monkeypatch):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    real_client = httpx.AsyncClient
    calls = []

    def handle(request):
        calls.append(request.url)
        return httpx.Response(
            200,
            json={
                "task_id": "task",
                "status": "waiting-file",
                "files": [
                    {
                        "file_id": "file",
                        "status": "waiting-file",
                        "upload": {
                            "url": "https://other-service/upload",
                            "headers": {},
                        },
                    }
                ],
            },
        )

    monkeypatch.setattr(
        mineru_tasks.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    with pytest.raises(PdfParserError, match="untrusted transfer link"):
        await LocalMinerUParser("http://mineru").parse_pdf(pdf, "paper.md", tmp_path)
    assert len(calls) == 1
