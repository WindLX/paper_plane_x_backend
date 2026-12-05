"""Cloud Tasks credentials stay on the configured API origin."""

import io
import json
import zipfile

import httpx
import pytest

from paper_plane_x_backend.services.pdf_parser import mineru_tasks
from paper_plane_x_backend.services.pdf_parser.base import PdfParserError
from paper_plane_x_backend.services.pdf_parser.cloud_mineru import CloudMinerUParser


@pytest.mark.parametrize("redirect", [False, True])
async def test_cloud_tasks_signed_transfers(tmp_path, monkeypatch, redirect):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("markdown.md", "# Paper")
    client = httpx.AsyncClient
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.host == "mineru.net":
            assert request.headers["Authorization"] == "Bearer token"
        else:
            assert "Authorization" not in request.headers
        if request.url.path == "/api/v1/tasks":
            assert request.method == "POST"
            assert json.loads(request.content)["ocr_mode"] == "ocr"
            return httpx.Response(
                202,
                json={
                    "task_id": "task",
                    "status": "waiting-file",
                    "files": [
                        {
                            "file_id": "file",
                            "status": "waiting-file",
                            "upload": {
                                "url": "https://store.invalid/input?signature=upload",
                                "headers": {"X-Upload": "required"},
                            },
                        },
                    ],
                },
            )
        if request.url.path == "/input":
            assert request.method == "PUT"
            assert request.headers["X-Upload"] == "required"
            assert request.content == b"%PDF"
            return httpx.Response(204)
        if request.url.path == "/api/v1/tasks/task":
            if redirect:
                return httpx.Response(
                    302, headers={"Location": "https://other.invalid"}
                )
            return httpx.Response(
                200,
                json={
                    "task_id": "task",
                    "status": "completed",
                    "files": [
                        {
                            "file_id": "file",
                            "status": "completed",
                            "result_url": "https://store.invalid/output?signature=download",
                        },
                    ],
                },
            )
        assert request.url.path == "/output"
        return httpx.Response(200, content=output.getvalue())

    monkeypatch.setattr(
        mineru_tasks.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )
    parser = CloudMinerUParser(api_key="token", ocr_mode="ocr")
    if redirect:
        with pytest.raises(PdfParserError, match="HTTP 302"):
            await parser.parse_pdf(pdf, "paper.md", tmp_path)
        assert len(requests) == 3
    else:
        result = await parser.parse_pdf(pdf, "paper.md", tmp_path)
        assert result.md_content == "# Paper"
        assert len(requests) == 4
