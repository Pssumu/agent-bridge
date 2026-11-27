# 报错代码

失败都会记进 `<run>/meta.json` 和 `rounds/<NN>/`（stdout.jsonl、stderr.log、reply.invalid.json），不会自动重试。把 code、message 和证据目录告诉用户，由用户决定重试（resume）、新开还是放弃。

## final 回执里的 status

| status / error.code | 含义 |
|---|---|
| `timeout` | 超过超时时间，已停止执行方。执行方可能已经收到任务 |
| `interrupted` | 桥接进程被中断（Ctrl+C / 被宿主停止），已回收执行方进程 |
| `reader_failed` | 读取执行方输出时出错，结果不可信 |
| `launch_failed` | 执行方启动或运行出错（路径失效等），跑 `doctor` |
| `no_session_id` | 执行方没启动成功（没拿到会话 ID）。看 stderr.log |
| `session_mismatch` | 续接得到的会话 ID 和记录不一致，或同一轮里出现了第二个会话 ID（`first` / `got`），结果不可信；已立即停止执行方，原记录不变 |
| `exit_code` | 执行方非 0 退出，常见：未登录、模型名错误、网络 |
| `not_completed` | 执行方没报告本轮正常完成（Codex 没有 turn.completed；Claude 的 result 是错误或没有结构化输出）；看 `diagnostics` |
| `missing_output` / `bad_json` / `schema_invalid` | 回复缺失或不符合格式。DeepSeek 偶尔会漏转义双引号；`reply.invalid.json` 里有原文，可以读给用户，但不算正式结果 |

## 退出码 2（未派发）

| code | 处理 |
|---|---|
| `not_configured` | 读 `setup.md` |
| `data_dir_required` | 首次部署没传数据目录：先问用户放哪里，再用 `--data-dir` 重新 setup |
| `bad_config` / `bad_argument` | 配置或参数值不合法，按 message 修正或重新 setup |
| `worker_unavailable` / `unknown_worker` | 跑 `doctor`，必要时重新 setup。Claude 执行方版本不在已验证范围、或发现托管配置时也报这个，见 `hosts.md` |
| `project_missing` / `request_unreadable` / `request_empty` | 修正参数 |
| `attachment_missing` / `attachment_unreadable` / `pandoc_missing` | 见 `attachments.md` |
| `busy` | 同一个 run 正在跑另一轮，等它结束 |
| `unsupported_task` / `unknown_task` | 这个执行方不支持该任务类型（如 Codex、Claude 不支持 implement） |
| `self_dispatch` | 执行方就是主窗口自己（如 Codex 派 codex）。用 `--worker` 换一个，或在 setup 里设 `default_worker_by_host` |
| `run_not_found` / `bad_run_id` | 用 `list` 或 `find` 找正确的 run_id |

退出码 3（含 `host_mismatch`、`host_unknown`）见 `sessions.md`；退出码 130 表示运行中被中断（已发 final，status 为 interrupted）。
