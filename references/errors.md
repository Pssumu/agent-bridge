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
| `data_dir_unwritable` / `data_io_failed` / `data_corrupt` | 已发 accepted，但结果没能完整写进数据目录。`worker_stage` 说明执行方进行到哪一步（`launching` = 可能没启动，`running` = 已收到任务，`finished` = 已跑完）；`worker_status` 是执行方本身的结果（只在已确定时出现）；`state_saved: false` 表示记录里这一轮可能还显示 running。`show` 只认记录里已确认完成的轮次，这时只给出 `unconfirmed_reply` 路径，不把回复当正式结果 |
| `missing_output` / `bad_json` / `schema_invalid` | 回复缺失或不符合格式。DeepSeek 偶尔会漏转义双引号；`reply.invalid.json` 里有原文，可以读给用户，但不算正式结果 |
| `output_limit_exceeded` | 执行方输出超过上限（stdout / stderr 各 8 MiB，单行 2 MiB），已停止。`stream`、`limit` 指出是哪条流、哪个上限；日志只保留上限以内的部分 |
| `reply_too_large` | 回复文件超过 2 MiB，不读取 |
| `termination_unverified` | 执行方报告正常完成，但确认不了它的进程都已退出：回复不作为正式结果，并留下清理记录（`cleanup_pending`），续接前要先处理，见 `sessions.md` |

final 里还有三段说明本轮怎么结束的：`status` 是主结果；`stop_reason` 是触发停止的原因（`completed` / `session_mismatch` / `output_limit_exceeded` / `timeout` / `reader_failed` / `signal`，同时发生时按这个顺序取前面的）；`cleanup` 是执行方进程组的终止状态（`gone` / `zombies_only` = 已停干净，`alive` / `unverified` = 没能确认）。没停干净时 final 带 `cleanup_pending`（标记 ID、进程组号），要告诉用户。

## 退出码 2（未派发）

执行方没有收到任务。当前对话的绑定不会改变（复核冲突、写绑定、把记录标成 running 在同一段锁里完成，派发前任何一步失败都会撤销），续接时原 run 的记录也不变。`send` 可能留下一条 status 为 failed、`error.code` 为 `not_dispatched` 的 run（`list` 能看到，仅供排查）；它不会出现在 `recent_runs` 里，也不会挡住下一次派发。

| code | 处理 |
|---|---|
| `not_configured` | 读 `setup.md` |
| `data_dir_required` | 首次部署没传数据目录：先问用户放哪里，再用 `--data-dir` 重新 setup |
| `bad_config` / `bad_argument` | 配置或参数值不合法，按 message 修正或重新 setup（例如配置里执行方的 `agent` 和它的 adapter 对不上）。主窗口名、执行方名只能用字母、数字、`. _ -`；会话 ID 不能含 `#` 和空白 |
| `worker_unavailable` / `unknown_worker` | 跑 `doctor`，必要时重新 setup。发现 Claude 托管配置时也报这个，见 `hosts.md` |
| `version_unverified` | 执行方版本不在已验证范围（`version`、`reason`）。告诉用户；重新实测后可以在配置里加 `"allow_unverified_version": true`（Codex 的下限不能覆盖）。放行的未验证版本只在 accepted 的 `warnings` 里提醒 |
| `version_probe_failed` | 读不到执行方版本（没启动、超时、非 0 退出、没有版本号）；可执行文件可能失效，跑 `doctor`。配置覆盖也放行不了 |
| `project_missing` / `request_unreadable` / `request_empty` | 修正参数 |
| `attachment_missing` / `attachment_unreadable` / `pandoc_missing` | 见 `attachments.md` |
| `busy` | 同一个 run 正在跑另一轮，或（写入任务）同一个数据目录下已有写入任务在跑（写入任务全局串行）；等它结束 |
| `marker_not_found` | `release` 的标记 ID 不对；用回执里 `markers[].marker` 的值 |
| `unsupported_task` / `unknown_task` | 这个执行方不支持该任务类型 |
| `write_guard_unavailable` | 写入任务装不上系统级写入保护，不派发（只读审核不受影响）。两类：执行方在这个版本不开放写入（0.5.0 只有 deepseek-oc 可写；codex 暂停、claude 0.5.1、dsh 以后），在建 run 之前就拒绝；或准备 / 预检没通过（不是 macOS、版本或平台没验收、模型不是 `deepseek/…`、有 opencode 托管配置、硬链接、目录太大、目录在 git 元数据里、git 元数据保护不了、代理起不来等，看 message 和附带字段），这时可能留下一条 `not_dispatched` 的 run（见下文）。**不要绕过**，把原因告诉用户 |
| `review_isolation_unavailable` | 只读审核派发前确认不了执行方的隔离（目前是 Codex：读不出生效的 MCP 配置，或有 MCP 服务器关不掉，`servers` 列出名字；或本机有 Codex 托管配置，`managed` 列出路径，托管层优先于桥接层的关闭参数），不派发，可能留下一条 `not_dispatched` 的 run。**不要绕过**，把原因告诉用户；可以换别的执行方 |
| `opencode_login_required` | opencode 写入任务的专用状态目录还没登录 DeepSeek。把回执里的 `command` 给用户，让用户本人在终端运行并粘贴 API key；不要代填密钥 |
| `project_not_allowed` | 这个目录不能作为写入任务的 `--project`（根目录、主目录或它们的上级、数据目录、路径有控制字符等）。请用户指定一个具体的项目目录。目录在 git 元数据里（`.git` 里面、裸仓库、gitdir）报的是 `write_guard_unavailable` |
| `proxy_config_invalid` | 读到的本机 http 代理设置（环境变量或系统代理）不合法，出站代理接不上。告诉用户检查代理设置 |
| `host_required` | 没写 `--host`，环境里却有别的主窗口的标记（如 `CODEX_THREAD_ID`）。按 SKILL.md 的表补上 `--host`；不要靠默认值 |
| `data_dir_unwritable` | 数据目录写不进去（`path`、`operation` 指出位置）。常见原因：主窗口命令跑在沙箱里（Codex workspace-write、dsh 默认沙箱），或目录权限不对。告诉用户放行或换目录 |
| `data_io_failed` / `data_corrupt` | 读写数据目录的其他错误；`data_corrupt` 是 `sessions.json`、`meta.json` 或配置文件不是合法 JSON 或结构不对（看 `path`）。不要自己删文件，告诉用户 |
| `config_unwritable` | setup 时配置文件写不进去 |
| `sandbox_unavailable` | 派发前预检确认当前命令在系统沙箱里（嵌套 `sandbox-exec` 以 71 退出），Codex 执行方的只读沙箱或 deepseek-oc 写入任务的 Seatbelt 套不上去（写入任务一定拦下，不派发）。让主窗口用不受沙箱限制的方式运行（如批准提升权限），或换 Claude 执行方。Codex 只读审核的预检因别的原因失败时不拦，只在 accepted 的 `warnings` 里写 `sandbox_unverified`；deepseek-oc 写入任务的预检任何失败都拒绝派发（`write_guard_unavailable`） |
| `self_dispatch` | 执行方就是主窗口自己（如 Codex 派 codex）。按实际启动的 agent 程序判断，不按模型：在 OpenCode 里选别家的模型不算自己。用 `--worker` 换一个，或在 setup 里设 `default_worker_by_host` |
| `worker_changed` | 这个 run 记录的执行方实现（`run_adapter` / `run_agent`）和当前配置（`current_adapter` / `current_agent`）不一致，原执行方会话续接不了。告诉用户，问是否新开（`send --new`） |
| `run_not_found` / `bad_run_id` | 用 `list` 或 `find` 找正确的 run_id |

final 里的 `warnings`：不算失败，但要转告用户。写入任务里出现 `[git_metadata_changed]` / `[git_metadata_unverified]` 时，提醒用户在检查 git 元数据之前先别在这个项目里执行 git 命令（详情在 final 的 `git_metadata`）。例如 Codex 在回复里转述了 `sandbox_apply` 报错——它的命令可能都没执行，结论可能不完整（真实的 Codex 事件流里没有命令失败的记录，只能从回复文字看出迹象）。

退出码 3（含 `host_mismatch`、`host_unknown`）见 `sessions.md`；退出码 130 表示运行中被中断（已发 final，status 为 interrupted）。
