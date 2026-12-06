"""WebDAV 备份归档与任务状态 API 模型."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type BackupPhase = Literal[
    "capturing",
    "uploading_files",
    "uploading_snapshot",
    "completed",
    "failed",
    "canceled",
]


class BackupFile(BaseModel):
    """远端 WebDAV 目录中的单个备份归档信息。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    name: str = Field(..., description="归档文件名（.tar.gz）")
    size: int | None = Field(default=None, description="文件大小（字节）")
    modified_at: datetime | None = Field(default=None, description="远端修改时间")


class BackupFileListResponse(BaseModel):
    """远端 WebDAV 备份归档列表响应。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    items: list[BackupFile] = Field(
        default_factory=list[BackupFile], description="按修改时间倒序排列的备份归档列表"
    )


class BackupRunRequest(BaseModel):
    """触发全量备份请求体（要求显式 JSON 负载，防止跨站表单直接提交）。"""

    model_config = ConfigDict(strict=True, extra="forbid")


class BackupJob(BaseModel):
    """单次实例备份任务状态快照。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    phase: BackupPhase = Field(..., description="当前备份阶段")
    filename: str = Field(..., description="本次备份生成的归档文件名")
    processed_files: int = Field(default=0, description="当前阶段已上传文件数")
    total_files: int | None = Field(default=None, description="当前阶段需上传文件数")
    skipped_files: int = Field(default=0, description="已存在远端而跳过的未变更文件数")
    bytes_done: int = Field(default=0, description="当前阶段已上传字节数")
    bytes_total: int | None = Field(default=None, description="当前阶段总字节数")
    error_code: str | None = Field(default=None, description="失败错误码")
    error: str | None = Field(default=None, description="失败原因说明")
