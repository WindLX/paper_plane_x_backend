import io
import re
import sqlite3
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from xml.sax.saxutils import escape

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from paper_plane_x_backend.api.dependencies import get_app_settings, get_backup_manager
from paper_plane_x_backend.main import app
from paper_plane_x_backend.services.app_settings import AppSettingsRepository
from paper_plane_x_backend.services.backup import manager as backup_jobs
from paper_plane_x_backend.services.backup.cli import app as backup_cli_app
from paper_plane_x_backend.services.backup.snapshot import BackupManifest
from paper_plane_x_backend.services.database import Database
from paper_plane_x_backend.services.paper.repository import PaperRepository
from paper_plane_x_backend.services.project.files import ProjectFileManager

ROOT = "/api/v1/settings/backup"


class DownloadStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    def __iter__(self):
        yield self.data

    async def __aiter__(self):
        yield self.data


class DavServer:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/vault/"}
        self.snapshot_upload_started = Event()
        self.snapshot_upload_continue = Event()
        self.reject_snapshot_move = False
        self.blob_put_count = 0

    def request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.url.host == "backup.example"
        assert request.headers["Authorization"].startswith("Basic ")

        if request.method == "MKCOL":
            self.dirs.add(path.rstrip("/") + "/")
            return httpx.Response(201)

        if request.method == "PROPFIND":
            dir_path = path.rstrip("/") + "/"
            if dir_path not in self.dirs:
                return httpx.Response(404)
            children = [
                (name, data)
                for name, data in self.files.items()
                if name.startswith(dir_path) and "/" not in name.removeprefix(dir_path)
            ]
            records = "".join(
                f"<D:response><D:href>{escape(name)}</D:href><D:propstat>"
                f"<D:prop><D:resourcetype/><D:getcontentlength>{len(data)}</D:getcontentlength>"
                "<D:getlastmodified>Sun, 06 Dec 2026 10:12:00 GMT</D:getlastmodified>"
                "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                for name, data in children
            )
            return httpx.Response(
                207, text=f'<D:multistatus xmlns:D="DAV:">{records}</D:multistatus>'
            )

        if request.method == "PUT":
            self.files[path] = request.read()
            if "/papers/" in path or "/projects/" in path:
                self.blob_put_count += 1
            if "/snapshots/" in path:
                self.snapshot_upload_started.set()
                assert self.snapshot_upload_continue.wait(5)
            return httpx.Response(201)

        if request.method == "MOVE":
            assert request.headers["Overwrite"] == "F"
            if self.reject_snapshot_move and "/snapshots/" in path:
                return httpx.Response(403)
            destination = httpx.URL(request.headers["Destination"]).path
            if destination in self.files:
                return httpx.Response(412)
            self.files[destination] = self.files.pop(path)
            return httpx.Response(201)

        if request.method == "GET" and path in self.files:
            data = self.files[path]
            return httpx.Response(
                200,
                stream=DownloadStream(data),
                headers={"Content-Length": str(len(data))},
            )

        return httpx.Response(404)


@pytest.fixture
def dav(monkeypatch: pytest.MonkeyPatch) -> DavServer:
    server = DavServer()
    transport = httpx.MockTransport(server.request)
    sync_client = httpx.Client
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *args, **kwargs: sync_client(*args, transport=transport, **kwargs),
    )
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: async_client(*args, transport=transport, **kwargs),
    )
    return server


@pytest.fixture
def sources(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    repo = AppSettingsRepository(data / "app_settings.toml")
    repo.update_pdf_parser({"local": {"output_dir": str(tmp_path / "active-papers")}})
    app.dependency_overrides[get_app_settings] = lambda: repo
    manager = get_backup_manager()
    monkeypatch.setattr(manager, "staging_root", data / ".backup-work")
    monkeypatch.setattr(manager, "index_path", data / ".backup-index.json")
    monkeypatch.setattr(manager, "projects_root", data / "projects")
    (data / "projects" / "prj-example").mkdir(parents=True)
    (data / "projects" / "prj-example" / "notes.md").write_text("Project note")
    (data / "logs").mkdir()
    (data / "logs" / "omit.log").write_text("not archived")
    return data


def configure(client: TestClient) -> None:
    assert client.get(ROOT).json()["has_password"] is False
    response = client.put(
        ROOT,
        json={
            "url": "https://backup.example/vault",
            "username": "backup",
            "password": "example-password",
            "concurrency": 4,
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "url": "https://backup.example/vault/",
        "username": "backup",
        "has_password": True,
        "concurrency": 4,
    }
    assert "example-password" not in client.get(ROOT).text
    response = client.put(
        ROOT, json={"url": "https://other.example/vault", "username": "backup"}
    )
    assert response.status_code == 422
    assert client.get(ROOT).json()["url"] == "https://backup.example/vault/"


def terminal_status(client: TestClient) -> dict[str, object]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = client.get(f"{ROOT}/status").json()
        if status["phase"] in {"completed", "failed", "canceled"}:
            return status
        time.sleep(0.01)
    pytest.fail("Backup did not reach a terminal state")


def test_incremental_backup_deduplicates_blobs_and_restores_via_cli(
    client: TestClient,
    db: Database,
    sources: Path,
    tmp_path: Path,
    dav: DavServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(client)
    paper_id = "pap-example"
    active = tmp_path / "active-papers" / paper_id
    active.mkdir(parents=True)
    raw = active / "original.pdf"
    raw.write_bytes(b"PDF bytes")
    images = active / "images"
    images.mkdir()
    image = images / "chart.png"
    image.write_bytes(b"image")
    (active / f"{paper_id}.md").write_text("Parsed paper")
    PaperRepository(db).create(
        paper_id=paper_id, raw_pdf_path=str(raw), images_paths=[str(image)]
    )

    capture_started, capture_continue = Event(), Event()
    capture = backup_jobs.capture_snapshot

    def controlled_capture(*args, **kwargs):
        capture_started.set()
        assert capture_continue.wait(5)
        return capture(*args, **kwargs)

    monkeypatch.setattr(backup_jobs, "capture_snapshot", controlled_capture)
    try:
        assert client.post(f"{ROOT}/run", json={}).status_code == 202
        assert capture_started.wait(3)
        assert client.get(f"{ROOT}/status").json()["phase"] == "capturing"
        assert client.get("/health").status_code == 200
        assert client.get(f"/api/v1/papers/{paper_id}").status_code == 200
        assert (
            client.patch(
                f"/api/v1/papers/{paper_id}", json={"title": "After snapshot"}
            ).status_code
            == 409
        )
        capture_continue.set()
        assert dav.snapshot_upload_started.wait(3)
        assert client.get(f"{ROOT}/files").json() == {"items": []}
        assert client.post(f"{ROOT}/run", json={}).status_code == 409
        assert (
            client.patch(
                f"/api/v1/papers/{paper_id}", json={"title": "After snapshot"}
            ).status_code
            == 200
        )
    finally:
        capture_continue.set()
        dav.snapshot_upload_continue.set()

    job = terminal_status(client)
    assert job["phase"] == "completed", job
    assert job["processed_files"] == 2
    assert job["skipped_files"] == 0
    filename = str(job["filename"])
    assert re.fullmatch(r"ppx-\d{8}T\d{6}Z-[0-9a-f]{8}\.tar\.gz", filename)

    files = client.get(f"{ROOT}/files").json()["items"]
    assert [entry["name"] for entry in files] == [filename]
    download = client.get(f"{ROOT}/files/{filename}")
    assert download.status_code == 200
    assert download.content == dav.files[f"/vault/snapshots/{filename}"]

    # 快照包仅含 app.db、app_settings.toml 与 manifest.json（papers/ 与 projects/ 均走增量 tar）
    with tarfile.open(fileobj=io.BytesIO(download.content), mode="r:gz") as archive:
        actual = {member.name for member in archive.getmembers() if member.isfile()}
        assert actual == {"app.db", "app_settings.toml", "manifest.json"}
        manifest_raw = archive.extractfile("manifest.json")
        assert manifest_raw is not None
        manifest = BackupManifest.model_validate_json(manifest_raw.read())
        assert {(entry.category, entry.entity_id) for entry in manifest.bundles} == {
            ("papers", paper_id),
            ("projects", "prj-example"),
        }

    # 第二次增量备份：未变更论文与项目全部跳过，0 次 PUT
    first_puts = dav.blob_put_count
    assert first_puts == 2
    monkeypatch.setattr(backup_jobs, "capture_snapshot", capture)
    assert client.post(f"{ROOT}/run", json={}).status_code == 202
    second_job = terminal_status(client)
    assert second_job["phase"] == "completed"
    assert second_job["processed_files"] == 0
    assert second_job["skipped_files"] == 2
    assert dav.blob_put_count == first_puts

    # 使用 ppx-backup CLI 离线恢复到空目录
    runner = CliRunner()
    list_res = runner.invoke(
        backup_cli_app,
        ["list", "--settings", str(sources / "app_settings.toml")],
    )
    assert list_res.exit_code == 0
    assert filename in list_res.stdout

    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("keep")
    refused = runner.invoke(
        backup_cli_app,
        [
            "restore",
            filename,
            "--target",
            str(non_empty),
            "--settings",
            str(sources / "app_settings.toml"),
        ],
    )
    assert refused.exit_code == 2

    restored = tmp_path / "restored-data"
    restore_res = runner.invoke(
        backup_cli_app,
        [
            "restore",
            filename,
            "--target",
            str(restored),
            "--settings",
            str(sources / "app_settings.toml"),
        ],
    )
    assert restore_res.exit_code == 0, restore_res.output
    assert (restored / "app_settings.toml").is_file()
    assert (
        restored / "projects" / "prj-example" / "notes.md"
    ).read_text() == "Project note"
    assert (
        restored / "papers" / paper_id / "original.pdf"
    ).read_bytes() == b"PDF bytes"
    assert (
        restored / "papers" / paper_id / "images" / "chart.png"
    ).read_bytes() == b"image"
    with sqlite3.connect(restored / "app.db") as conn:
        assert conn.execute(
            "SELECT title FROM papers WHERE paper_id = ?", (paper_id,)
        ).fetchone() == (None,)


def test_failed_capture_does_not_publish_and_releases_write_gate(
    client: TestClient,
    db: Database,
    sources: Path,
    dav: DavServer,
) -> None:
    configure(client)
    paper_id = "pap-missing"
    PaperRepository(db).create(paper_id=paper_id)
    (sources / "app_settings.toml").unlink()
    assert client.post(f"{ROOT}/run", json={}).status_code == 202
    status = terminal_status(client)
    assert status["error_code"] == "snapshot_error"
    assert not dav.files
    assert (
        client.patch(
            f"/api/v1/papers/{paper_id}", json={"title": "write works"}
        ).status_code
        == 200
    )


def test_failed_publish_preserves_local_archive_but_hides_partial(
    client: TestClient,
    sources: Path,
    dav: DavServer,
) -> None:
    configure(client)
    dav.reject_snapshot_move = True
    dav.snapshot_upload_continue.set()
    assert client.post(f"{ROOT}/run", json={}).status_code == 202
    job = terminal_status(client)
    assert job["error_code"] == "webdav_error"
    assert len(list((sources / ".backup-work").glob(f"*/{job['filename']}"))) == 1
    assert client.get(f"{ROOT}/files").json() == {"items": []}
    assert client.get(f"{ROOT}/files/not-a-backup.zip").status_code == 404


def test_backup_reports_busy_during_an_active_project_write(
    client: TestClient,
    sources: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(client)
    project = client.post("/api/v1/projects", json={"name": "In progress"}).json()
    path = f"/api/v1/projects/{project['project_id']}/files/content"

    write_started, write_continue = Event(), Event()
    write_file = ProjectFileManager.write_file

    def controlled_write(self, *args, **kwargs):
        write_started.set()
        assert write_continue.wait(5)
        return write_file(self, *args, **kwargs)

    monkeypatch.setattr(ProjectFileManager, "write_file", controlled_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.put, path, json={"file_path": "/new.md", "content": "data"}
        )
        try:
            assert write_started.wait(3)
            response = client.post(f"{ROOT}/run", json={})
            assert response.status_code == 409
            assert response.json()["detail"]["code"] == "backup_busy"
            assert client.get(f"{ROOT}/status").json() is None
        finally:
            write_continue.set()
        assert future.result(timeout=3).status_code == 200


def test_cancel_backup_aborts_upload_and_cleans_work_dir(
    client: TestClient,
    sources: Path,
    dav: DavServer,
) -> None:
    configure(client)
    assert client.post(f"{ROOT}/cancel").status_code == 409

    assert client.post(f"{ROOT}/run", json={}).status_code == 202
    try:
        assert dav.snapshot_upload_started.wait(3)
        cancel_resp = client.post(f"{ROOT}/cancel")
        assert cancel_resp.status_code == 200
    finally:
        dav.snapshot_upload_continue.set()

    job = terminal_status(client)
    assert job["phase"] == "canceled", job
    assert job["error_code"] is None
    assert client.get(f"{ROOT}/files").json() == {"items": []}
    work_root = sources / ".backup-work"
    assert not work_root.exists() or not any(work_root.iterdir())
    assert client.post(f"{ROOT}/cancel").status_code == 409
