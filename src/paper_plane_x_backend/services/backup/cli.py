"""Paper Plane X 离线备份恢复 CLI（ppx-backup）。"""

from __future__ import annotations

import getpass
import os
import shutil
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Annotated

import typer

from paper_plane_x_backend.services.app_settings import AppSettingsRepository
from paper_plane_x_backend.services.backup.snapshot import (
    BackupManifest,
    ManifestBundleEntry,
    SnapshotError,
    validate_safe_name,
)
from paper_plane_x_backend.services.backup.webdav import BackupError, WebDavClient

app = typer.Typer(
    no_args_is_help=True,
    help="Paper Plane X WebDAV 增量备份离线查看与恢复工具（恢复前请停止后端服务）。",
)

_DEFAULT_SETTINGS_PATH = Path("data/app_settings.toml")


def _resolve_client(
    *,
    settings_path: Path | None,
    url: str | None,
    username: str | None,
) -> tuple[WebDavClient, int]:
    """按 CLI 参数 → 环境变量 → app_settings.toml 优先级构造 WebDavClient。"""
    resolved_url = url or os.environ.get("PPX_BACKUP_URL") or ""
    resolved_user = username or os.environ.get("PPX_BACKUP_USERNAME") or ""
    resolved_pass = os.environ.get("PPX_BACKUP_PASSWORD") or ""
    default_concurrency = 3

    if settings_path is not None and settings_path.is_file():
        cfg = AppSettingsRepository(settings_path).get_backup()
        resolved_url = resolved_url or cfg.url
        resolved_user = resolved_user or cfg.username
        resolved_pass = resolved_pass or (cfg.password or "")
        default_concurrency = cfg.concurrency

    if not resolved_url or not resolved_user:
        typer.echo(
            "缺少 WebDAV 配置：请提供 --settings（含 [backup] 配置）或 --url 与 --username。",
            err=True,
        )
        raise typer.Exit(2)

    if not resolved_pass:
        resolved_pass = getpass.getpass("WebDAV password: ")
        if not resolved_pass:
            typer.echo("密码不能为空。", err=True)
            raise typer.Exit(2)

    return WebDavClient(resolved_url, resolved_user, resolved_pass), default_concurrency


def _ensure_empty_target(target: Path) -> None:
    if target.exists():
        if not target.is_dir():
            typer.echo(f"目标路径不是目录：{target}", err=True)
            raise typer.Exit(2)
        if any(target.iterdir()):
            typer.echo(
                f"目标目录非空，为避免覆盖现有数据已中止：{target}。请指定空目录或新目录。",
                err=True,
            )
            raise typer.Exit(2)


def _safe_extract_tar(archive_path: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(archive_path, "r:*") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise SnapshotError(f"Unsafe archive member path: {member.name}")
            target_path = (dest / member_path).resolve()
            try:
                target_path.relative_to(dest_resolved)
            except ValueError as exc:
                raise SnapshotError(
                    f"Archive member escapes target directory: {member.name}"
                ) from exc
            src = tar.extractfile(member)
            if src is None:
                continue
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with target_path.open("wb") as out:
                shutil.copyfileobj(src, out)


def restore_snapshot(
    client: WebDavClient,
    snapshot_name: str,
    target: Path,
    *,
    concurrency: int = 3,
) -> int:
    """将指定远端快照与依赖的论文 tar 完整还原到空目标目录，返回还原论文数。"""
    _ensure_empty_target(target)
    with tempfile.TemporaryDirectory(prefix="ppx-restore-") as temp_root:
        work = Path(temp_root)
        archive_path = work / snapshot_name
        extracted_dir = work / "snapshot"
        tars_dir = work / "tars"
        extracted_dir.mkdir()
        tars_dir.mkdir()

        client.download_snapshot(snapshot_name, archive_path)
        _safe_extract_tar(archive_path, extracted_dir)

        for required in ("app.db", "app_settings.toml", "manifest.json"):
            if not (extracted_dir / required).is_file():
                raise SnapshotError(f"Snapshot archive is missing: {required}")

        manifest = BackupManifest.model_validate_json(
            (extracted_dir / "manifest.json").read_text(encoding="utf-8")
        )

        target.mkdir(parents=True, exist_ok=True)

        def _restore_bundle(entry: ManifestBundleEntry) -> None:
            entity_id = validate_safe_name(
                entry.entity_id, label=f"{entry.category} id"
            )
            local_tar = tars_dir / f"{entry.category}-{entry.archive_name}"
            try:
                client.download_bundle_archive(
                    entry.category, entry.archive_name, local_tar
                )
                _safe_extract_tar(local_tar, target / entry.category / entity_id)
            finally:
                local_tar.unlink(missing_ok=True)

        if manifest.bundles:
            workers = max(1, min(concurrency, len(manifest.bundles)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(_restore_bundle, entry) for entry in manifest.bundles
                ]
                for future in as_completed(futures):
                    future.result()

        shutil.copyfile(extracted_dir / "app.db", target / "app.db")
        shutil.copyfile(
            extracted_dir / "app_settings.toml", target / "app_settings.toml"
        )
        return len(manifest.bundles)


@app.command("list", help="列出远端 WebDAV snapshots/ 目录中的可用快照。")
def list_snapshots(
    settings: Annotated[
        Path | None,
        typer.Option("--settings", help="本地 app_settings.toml 路径。"),
    ] = _DEFAULT_SETTINGS_PATH,
    url: Annotated[
        str | None,
        typer.Option("--url", help="WebDAV 目录 HTTPS 地址（覆盖配置文件）。"),
    ] = None,
    username: Annotated[
        str | None,
        typer.Option("--username", help="WebDAV 账号（覆盖配置文件）。"),
    ] = None,
) -> None:
    client, _ = _resolve_client(settings_path=settings, url=url, username=username)
    try:
        archives = client.list_archives()
    except BackupError as exc:
        typer.echo(f"列举快照失败：{exc}", err=True)
        raise typer.Exit(1) from exc

    if not archives:
        typer.echo("远端暂无可用快照。")
        return
    for item in archives:
        size_str = f"{item.size} B" if item.size is not None else "-"
        time_str = item.modified_at.isoformat() if item.modified_at else "-"
        typer.echo(f"{item.name}\t{size_str}\t{time_str}")


@app.command("restore", help="从远端 WebDAV 增量快照恢复到空目录或新目录。")
def restore_command(
    snapshot: Annotated[
        str | None,
        typer.Argument(help="快照文件名（如 ppx-20261206T120000Z-xxxx.tar.gz）。"),
    ] = None,
    latest: Annotated[
        bool,
        typer.Option("--latest", help="自动选择远端最新的快照。"),
    ] = False,
    target: Annotated[
        Path,
        typer.Option("--target", help="恢复目标目录（必须不存在或为空目录）。"),
    ] = Path("./data-restored"),
    settings: Annotated[
        Path | None,
        typer.Option("--settings", help="本地 app_settings.toml 路径。"),
    ] = _DEFAULT_SETTINGS_PATH,
    url: Annotated[
        str | None,
        typer.Option("--url", help="WebDAV 目录 HTTPS 地址（覆盖配置文件）。"),
    ] = None,
    username: Annotated[
        str | None,
        typer.Option("--username", help="WebDAV 账号（覆盖配置文件）。"),
    ] = None,
    concurrency: Annotated[
        int | None,
        typer.Option(
            "--concurrency", min=1, max=8, help="并发下载论文归档数量（1-8）。"
        ),
    ] = None,
) -> None:
    if not snapshot and not latest:
        typer.echo("请指定快照文件名，或传入 --latest。", err=True)
        raise typer.Exit(2)

    client, default_concurrency = _resolve_client(
        settings_path=settings, url=url, username=username
    )
    workers = concurrency or default_concurrency

    try:
        selected = snapshot
        if latest:
            archives = client.list_archives()
            if not archives:
                typer.echo("远端没有可恢复的快照。", err=True)
                raise typer.Exit(1)
            selected = archives[0].name
        assert selected is not None
        typer.echo(f"正在恢复快照 {selected} 到 {target}（并发数 {workers}）…")
        paper_count = restore_snapshot(client, selected, target, concurrency=workers)
    except (BackupError, SnapshotError, OSError) as exc:
        typer.echo(f"恢复失败：{exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo(
        f"恢复完成：{target}（共还原 {paper_count} 篇论文目录，以及 projects/、app.db 与 app_settings.toml）。"
    )
