"""One-time migration of PPX's saved Cloud MinerU settings to the Tasks API."""

import argparse
import os
import shutil
import tempfile
from pathlib import Path

import rtoml

from paper_plane_x_backend.models.app_settings import AppSettings


def main() -> None:
    """停服后单次运行，保留云端 Token 和本地解析器配置。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path)
    path = parser.parse_args().settings
    data = rtoml.load(path)
    cloud = data.get("pdf_parser", {}).get("cloud")
    if not isinstance(cloud, dict):
        return
    # 只改官方旧地址，自定义服务地址由管理员按其部署确认。
    old = dict(cloud)
    if str(cloud.get("base_url", "")).rstrip("/") == "https://mineru.net":
        cloud["base_url"] = "https://mineru.net/api"
    if "is_ocr" in cloud:
        cloud.setdefault("ocr_mode", "ocr" if cloud.pop("is_ocr") else "auto")
    for field in ("model_version", "enable_formula", "enable_table", "language"):
        cloud.pop(field, None)
    if cloud == old:
        return
    # 校验整个配置后才替换原文件；包含 Token 的备份不允许组或其他用户读取。
    AppSettings.model_validate(data)
    backup = path.with_name(path.name + ".before-mineru-tasks")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        try:
            staged.write(rtoml.dumps(data).encode())
            staged.flush()
            with os.fdopen(
                os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
            ) as saved:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, saved)
            os.replace(staged.name, path)
        finally:
            Path(staged.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
