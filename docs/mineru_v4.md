# MinerU 4 本地部署与接口迁移

PPX 的本地解析器使用 **MinerU 4.3.0 Tasks API**。`base_url` 填服务的基础地址，不含 `/v1`；`output_dir` 是 PPX 本机保存结果的目录。[云端 MinerU](./mineru_cloud_api.md) 使用同一 Tasks 协议和独立的 Token。

PPX 提交 `POST /v1/tasks`，仅按返回的 PUT 地址上传缺失字节，轮询 `GET /v1/tasks/{task_id}`，从文件的 `result_url` 下载默认 ZIP 并读取其中的 `markdown.md` 和引用图片。请求使用 `standard`、`ocr_mode=auto`、`page_range=all`。不支持 4.0.x 的旧上传与任务接口。

## PPX 先接收 PDF，再后台解析

CLI 使用 `POST /api/v1/parse/tasks`，以 multipart 发送 `pdf_file` 和可选 `output_md_name`。PPX 接收文件后即返回 `202`、`task_id`、`status_url`，不等待 MinerU 冷启动或解析完成。

查询 `GET /api/v1/parse/tasks/{task_id}`。状态包括 `queued`、`waiting_for_mineru`、`parsing` 和终态 `completed/failed`。完成后通过 `GET /api/v1/parse/tasks/{task_id}/result` 获取 Markdown 和图片；失败任务返回 `error.code` 和 `error.message`。CLI 的 `--timeout` 是等待预算；退出码 3 时可用 `ppx pdf wait --task-id <id> --save-dir <dir>` 续等。

独立解析不入库，任务状态与终态结果在内存中暂存 30 分钟，最多同时执行两个独立解析，队列上限 16 个，单份上传上限 512 MiB。任务结束后立即清理临时工作目录。

独立 PDF 解析只提供 Tasks API。完成后的结果接口返回 `md_content`、base64 `images` 和 `parser_type`；CLI 成功输出字段保持不变。
