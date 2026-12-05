# MinerU 云端 Tasks API

在 PPX 的「设置 → PDF 解析器」选择「云端 MinerU」，填写官方基础地址 `https://mineru.net/api`（不含 `/v1`）及 MinerU API Token。按文档选择自动 OCR、原生文本或强制 OCR。PPX 使用官方 Standard PDF 档位，公式、表格和语言由服务决定。旧精准解析 API 的模型版本及识别开关已移除。

PPX 通过 `POST /api/v1/tasks` 创建任务，使用返回的预签名 URL 上传缺失的 PDF 字节，然后轮询 `GET /api/v1/tasks/{task_id}` 并下载该文件的结果 ZIP。API Token 只发送到所配置的 API 源，不发送给对象存储。云端模式会将文档上传给所选服务；要在实验室内解析，选择「本地 MinerU」。

从旧版升级时，如果已有 `data/app_settings.toml`，先停止后端，再用新版本的 Python 环境一次性运行：

```bash
uv run python scripts/migrate_mineru_tasks_settings.py data/app_settings.toml
```

使用发布镜像的 Docker Compose 部署，在包含 Compose 文件的目录执行（`backend` 应指向新版镜像）：

```bash
docker compose stop backend
docker compose pull backend
docker compose run --rm --no-deps backend uv run --no-sync python scripts/migrate_mineru_tasks_settings.py /app/data/app_settings.toml
docker compose up -d backend
```

脚本保留 Token 和所选解析器，将官方旧基础地址改为新地址，把原来的强制 OCR 开关迁移成 OCR 模式，并在同目录写入 `app_settings.toml.before-mineru-tasks` 供恢复。自定义地址需要指向支持 Tasks API 的服务基础地址。源码部署迁移后重新启动后端并更新配套控制台；Docker 镜像已内置新版控制台。

## English

Choose Cloud MinerU under Settings → PDF Parser. Use `https://mineru.net/api` (without `/v1`) and a MinerU API token. PPX uses the Standard tier and lets you choose automatic OCR, native text, or forced OCR. It sends its API token only to the API origin, not to signed storage URLs. If upgrading with an existing `data/app_settings.toml`, stop the backend, run the migration above in the new Python environment or Compose image, then restart. The script keeps the token and creates `app_settings.toml.before-mineru-tasks` for rollback.

[Official Tasks protocol](https://opendatalab.github.io/MinerU/usage/tasks/) · [Official cloud base URL](https://opendatalab.github.io/MinerU/next/api/)
