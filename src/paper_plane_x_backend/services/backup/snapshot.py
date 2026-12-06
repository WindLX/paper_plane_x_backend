"""增量实例快照采集：在线备份 SQLite、复制配置，并按实体目录为 papers/ 与 projects/ 生成去重清单。"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NamedTuple, cast

from pydantic import BaseModel, ConfigDict, Field

from paper_plane_x_backend.services.app_settings import AppSettingsRepository
from paper_plane_x_backend.services.database import Database
from paper_plane_x_backend.services.pdf_parser.factory import get_pdf_parser_save_dir

_HASH_CHUNK_BYTES = 1024 * 1024

type BundleCategory = Literal["papers", "projects"]


class SnapshotError(Exception):
    """必需的备份源缺失或不可读时抛出。"""


class ManifestBundleEntry(BaseModel):
    """快照清单中的单个实体目录归档条目（论文或项目）。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    category: BundleCategory = Field(..., description="目录类别：papers 或 projects")
    entity_id: str = Field(
        ..., min_length=1, description="实体目录名（paper_id / project_id）"
    )
    archive_name: str = Field(
        ..., description="远端不可变 tar 归档文件名（<entity_id>-<hash16>.tar）"
    )
    size: int = Field(..., ge=0, description="该实体目录下文件总字节数")


class BackupManifest(BaseModel):
    """每次增量备份生成的轻量清单文件（manifest.json）。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    version: Literal[2] = Field(default=2, description="清单格式版本号")
    created_at: str = Field(..., description="快照采集 UTC ISO 时间")
    bundles: list[ManifestBundleEntry] = Field(
        default_factory=list[ManifestBundleEntry],
        description="纳入快照的所有论文与项目归档清单",
    )


class CapturedSnapshot(NamedTuple):
    """停写窗口结束后的不可变采集产物。"""

    snapshot_dir: Path
    bundles_stage_dir: Path
    manifest: BackupManifest


def validate_safe_name(name: str, *, label: str) -> str:
    """校验单段目录/文件名安全性，禁止路径分隔符与父目录引用。"""
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or Path(name).name != name
    ):
        raise SnapshotError(f"Unsafe {label}: {name}")
    return name


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _load_hash_cache(index_path: Path | None) -> dict[str, tuple[int, int, str]]:
    if index_path is None or not index_path.is_file():
        return {}
    try:
        raw: object = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    cache: dict[str, tuple[int, int, str]] = {}
    for key, value in cast(dict[object, object], raw).items():
        if not isinstance(key, str) or not isinstance(value, list):
            continue
        items = cast(list[object], value)
        if (
            len(items) == 3
            and isinstance(items[0], int)
            and isinstance(items[1], int)
            and isinstance(items[2], str)
            and len(items[2]) == 64
        ):
            cache[key] = (items[0], items[1], items[2])
    return cache


def _save_hash_cache(
    index_path: Path | None, cache: dict[str, tuple[int, int, str]]
) -> None:
    if index_path is None:
        return
    serialized = json.dumps(
        {key: [size, mtime, sha] for key, (size, mtime, sha) in cache.items()}
    )
    temp_path: Path | None = None
    try:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=index_path.parent, delete=False, mode="w", encoding="utf-8"
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(serialized)
        os.replace(temp_path, index_path)
        temp_path = None
    except OSError:
        pass
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _link_or_copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def _scan_bundles(
    source_root: Path,
    category: BundleCategory,
    bundles_stage_dir: Path,
    old_cache: dict[str, tuple[int, int, str]],
    new_cache: dict[str, tuple[int, int, str]],
    label: str,
) -> list[ManifestBundleEntry]:
    if not source_root.exists():
        return []
    if not source_root.is_dir():
        raise SnapshotError(f"{label} is not a directory.")

    entries: list[ManifestBundleEntry] = []
    for entity_dir in sorted(source_root.iterdir()):
        if not entity_dir.is_dir():
            continue
        entity_id = validate_safe_name(entity_dir.name, label=f"{category} id")
        entity_files = sorted(p for p in entity_dir.rglob("*") if p.is_file())
        if not entity_files:
            continue

        bundle_digest = hashlib.sha256()
        total_size = 0
        staged_root = bundles_stage_dir / category / entity_id
        for file_path in entity_files:
            rel_in_entity = file_path.relative_to(entity_dir).as_posix()
            cache_key = f"{category}/{entity_id}/{rel_in_entity}"
            try:
                st = file_path.stat()
                cached = old_cache.get(cache_key)
                if (
                    cached is not None
                    and cached[0] == st.st_size
                    and cached[1] == st.st_mtime_ns
                ):
                    file_sha = cached[2]
                else:
                    file_sha = _hash_file(file_path)
                new_cache[cache_key] = (st.st_size, st.st_mtime_ns, file_sha)
                _link_or_copy(file_path, staged_root / rel_in_entity)
            except OSError as exc:
                raise SnapshotError(
                    f"{label} ({cache_key}) could not be read."
                ) from exc
            total_size += st.st_size
            bundle_digest.update(f"{rel_in_entity}:{file_sha}\n".encode())

        archive_name = f"{entity_id}-{bundle_digest.hexdigest()[:16]}.tar"
        entries.append(
            ManifestBundleEntry(
                category=category,
                entity_id=entity_id,
                archive_name=archive_name,
                size=total_size,
            )
        )
    return entries


def capture_snapshot(
    db: Database,
    app_settings: AppSettingsRepository,
    projects_root: Path,
    work_dir: Path,
    *,
    index_path: Path | None = None,
) -> CapturedSnapshot:
    """在停写窗口内采集 SQLite 与设置，并通过硬链接固定 papers/ 与 projects/ 各实体目录。"""
    snapshot_dir = work_dir / "snapshot"
    bundles_stage_dir = work_dir / "bundles"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    bundles_stage_dir.mkdir(parents=True, exist_ok=True)

    if not db.db_path.is_file():
        raise SnapshotError("The configured SQLite database is missing.")

    # 1. 在线备份 SQLite 数据库
    with (
        db.get_connection() as source,
        closing(sqlite3.connect(snapshot_dir / "app.db")) as replica,
    ):
        source.backup(replica)

    # 2. 复制运行时设置
    if not app_settings.path.is_file():
        raise SnapshotError("Runtime settings file is missing.")
    try:
        shutil.copyfile(app_settings.path, snapshot_dir / "app_settings.toml")
    except OSError as exc:
        raise SnapshotError("Runtime settings could not be copied.") from exc

    # 3. 统一按实体目录扫描 projects/ 与 papers/，硬链接固定当前版本
    old_cache = _load_hash_cache(index_path)
    new_cache: dict[str, tuple[int, int, str]] = {}
    bundles: list[ManifestBundleEntry] = []
    bundles.extend(
        _scan_bundles(
            projects_root,
            "projects",
            bundles_stage_dir,
            old_cache,
            new_cache,
            "Project storage",
        )
    )
    papers_root = get_pdf_parser_save_dir(app_settings.get(), "paper").parent
    bundles.extend(
        _scan_bundles(
            papers_root,
            "papers",
            bundles_stage_dir,
            old_cache,
            new_cache,
            "Paper storage",
        )
    )

    manifest = BackupManifest(
        created_at=datetime.now(timezone.utc).isoformat(),
        bundles=bundles,
    )
    (snapshot_dir / "manifest.json").write_text(
        manifest.model_dump_json(indent=2), encoding="utf-8"
    )
    _save_hash_cache(index_path, new_cache)
    return CapturedSnapshot(
        snapshot_dir=snapshot_dir,
        bundles_stage_dir=bundles_stage_dir,
        manifest=manifest,
    )
