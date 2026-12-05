"""Verify the one-time MinerU settings upgrade on an isolated config."""

import subprocess
import sys
from pathlib import Path
from stat import S_IMODE

import rtoml

from paper_plane_x_backend.models.app_settings import AppSettings


def test_migration_preserves_credentials_and_backs_up_settings(tmp_path: Path) -> None:
    config = tmp_path / "app_settings.toml"
    original = b"""[pdf_parser]
type = "cloud_mineru"
[pdf_parser.local]
base_url = "http://mineru.invalid:7860"
output_dir = "./data/papers"
[pdf_parser.cloud]
base_url = "https://mineru.net/"
api_key = "synthetic-token"
is_ocr = true
model_version = "pipeline"
enable_formula = true
enable_table = true
language = "en"
"""
    config.write_bytes(original)
    script = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "migrate_mineru_tasks_settings.py"
    )
    command = [sys.executable, str(script), str(config)]
    subprocess.run(command, check=True, capture_output=True, timeout=10)

    backup = config.with_name("app_settings.toml.before-mineru-tasks")
    assert backup.read_bytes() == original
    assert S_IMODE(backup.stat().st_mode) == 0o600

    parsed = AppSettings.model_validate(rtoml.load(config)).pdf_parser
    assert parsed.type.value == "cloud_mineru"
    assert parsed.local.base_url == "http://mineru.invalid:7860"
    assert parsed.local.output_dir == Path("data/papers")
    assert parsed.cloud.model_dump() == {
        "base_url": "https://mineru.net/api",
        "api_key": "synthetic-token",
        "ocr_mode": "ocr",
    }

    migrated = config.read_bytes()
    subprocess.run(command, check=True, capture_output=True, timeout=10)
    assert config.read_bytes() == migrated
    assert backup.read_bytes() == original
