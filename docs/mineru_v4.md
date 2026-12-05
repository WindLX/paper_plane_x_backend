# MinerU 4 本地部署与接口迁移

PPX 的本地解析器使用 **MinerU 4.3.0 Tasks API**。`base_url` 填服务的基础地址，不含 `/v1`；`output_dir` 是 PPX 本机保存结果的目录。[云端 MinerU](./mineru_cloud_api.md) 使用同一 Tasks 协议和独立的 Token。

PPX 提交 `POST /v1/tasks`，仅按返回的 PUT 地址上传缺失字节，轮询 `GET /v1/tasks/{task_id}`，从文件的 `result_url` 下载默认 ZIP 并读取其中的 `markdown.md` 和引用图片。请求使用 `standard`、`ocr_mode=auto`、`page_range=all`。不支持 4.0.x 的旧上传与任务接口。

## PPX 先接收 PDF，再后台解析

新版 CLI 默认使用 `POST /api/v1/parse/pdf/tasks`，以 multipart 发送 `pdf_file` 和可选 `output_md_name`，并在 `Idempotency-Key` 请求头发送客户端生成的 UUIDv4。PPX 保存上传和任务记录后即返回 `202`、`task_id`、`status_url`，不等待 MinerU。同一 ID 重试返回同一任务；复用 ID 但更换输入内容、文件名或输出名会返回 `409`。

查询 `GET /api/v1/parse/pdf/tasks/{task_id}`。状态包括 `queued`、`waiting_for_mineru`、`parsing` 和终态 `completed/failed`；等待 MinerU 不代表已确认正在加载模型，正在解析来自上游的运行状态。成功后用 `result_url` 获取 Markdown 和图片。失败任务返回 `error.code` 和 `error.message`。CLI 的 `--timeout` 是等待预算；退出码 3 时用 `ppx pdf wait --task-id <id> --save-dir <dir>` 续等。

独立解析不入库。PPX 单实例持有 `data/pdf-tasks`，最多同时执行两个独立解析，接收队列最多容纳 16 个未结束任务，单份上传上限 512 MiB。任务结束即移除原始上传和工作文件；终态记录与结果保留 24 小时。重启后保留已有结果，并将未完成任务标记为 `backend_interrupted`，避免重复提交可能仍在运行的上游任务。任务 ID 可读取相应结果，应当像访问链接一样保管；不要把无额外认证的 PPX 暴露给不可信用户。

独立 PDF 解析只提供 Tasks API。完成后的结果接口返回 `md_content`、base64 `images` 和 `parser_type`；CLI 成功输出字段保持不变。
