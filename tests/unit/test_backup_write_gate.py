import asyncio
from pathlib import Path

import pytest

from paper_plane_x_backend.services.app_settings import (
    AppSettingsRepository,
    AppSettingsRepositoryError,
)
from paper_plane_x_backend.services.backup.webdav import BackupError, WebDavClient
from paper_plane_x_backend.services.write_gate import WriteGate


async def test_active_writer_blocks_capture_and_queued_worker_waits_for_release() -> (
    None
):
    gate = WriteGate()
    with gate.try_write() as entered:
        assert entered
        assert not gate.begin_snapshot()

    assert gate.begin_snapshot()
    with gate.try_write() as entered:
        assert not entered

    entered_worker = asyncio.Event()

    async def worker() -> None:
        async with gate.write():
            entered_worker.set()
            assert not gate.begin_snapshot()

    task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    assert not entered_worker.is_set()
    gate.end_snapshot()
    await task
    assert entered_worker.is_set()


def test_app_settings_backup_persists_in_toml_and_validates_url(
    tmp_path: Path,
) -> None:
    repo = AppSettingsRepository(tmp_path / "nested" / "app_settings.toml")
    with pytest.raises(BackupError) as unconfigured:
        WebDavClient.from_config(repo.get_backup())
    assert unconfigured.value.status == 409

    saved = repo.update_backup(
        url="https://backup.example/vault",
        username="alice",
        password="secret",
    )
    assert saved.url == "https://backup.example/vault/"
    assert saved.password == "secret"
    assert (tmp_path / "nested" / "app_settings.toml").is_file()

    # 同地址同账号留空密码时保留已存密码
    kept = repo.update_backup(
        url="https://backup.example/vault/",
        username="alice",
        password=None,
    )
    assert kept.password == "secret"
    client = WebDavClient.from_config(repo.get_backup())
    assert client.url == "https://backup.example/vault/"

    # 非 HTTPS 或带 query/userinfo 均拒绝
    for bad_url in (
        "http://backup.example/vault/",
        "https://user:pass@backup.example/vault/",
        "https://backup.example/vault/?a=1",
    ):
        with pytest.raises(AppSettingsRepositoryError) as exc_info:
            repo.update_backup(url=bad_url, username="alice", password="secret")
        assert exc_info.value.error_code == "invalid_url"
