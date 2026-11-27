# 主窗口：怎么调用、怎么等待

每个主窗口的记录各管各的：run 记下是哪个主窗口建的，**不能跨主窗口续接**（`host_mismatch`），“最近有别的对话”的提醒也只看同一个主窗口。主窗口名只认显式的 `--host`（其次是环境变量 `AGENT_BRIDGE_HOST`，再默认 `claude`），不会根据环境变量去猜。

## Claude Code（桌面客户端 / CLI）

- 参数：`--host claude --host-session ${CLAUDE_SESSION_ID}`（skill 加载时会替换成真实 ID；没替换就省略 `--host-session`）。
- 用 Bash 工具的后台运行（`run_in_background: true`）执行 send / resume，然后告诉用户“已派给 <执行方>，run_id 是 …”，结束这一轮。
- 执行方结束时宿主会自动叫醒你。不要轮询，不要读后台输出文件。
- 被叫醒后看最后一行 final 回执，再 `show`。
- 用户在等待时问进度：说还在运行；可以 `agent-bridge show --run <id>` 看状态。

## Codex（CLI / 桌面客户端）

- 参数：`--host codex --host-session "$CODEX_THREAD_ID"`。变量为空时工具会当作没有会话 ID，这时靠对话里记下的 run_id 续接。
- 前台运行 send / resume，桥接工具自己计时（默认 20 分钟）。
- Codex 的单次命令等待窗口有限（初始约 30 秒，续等每次最多约 300 秒）：命令没结束时继续等待同一个命令会话；不要把命令会话 ID 当成执行方的会话 ID。
- stdout 只有两行短回执，完整结果用 `show` 读。
- 默认执行方：配置里的 `default_worker_by_host.codex`（例如 claude）；没有就用全局 `default_worker`。派给 codex 会被拒绝（`self_dispatch`）。

### Codex 沙箱要放行哪些操作

Codex 在受限沙箱（如 workspace-write + on-request）里时，下面几步都会被拦，需要用户批准或调整 Codex 配置：

| 步骤 | 需要的权限 |
|---|---|
| 写请求文件 | 写到工作区外时需要写权限（放在工作区里可以避免） |
| `find` / `send` / `resume` / `clean` | 写数据目录（会话锁、`sessions.json`、run 目录） |
| 启动 claude / opencode | 执行外部程序、联网 |
| Claude 执行方保存会话 | Claude 自己写 `~/.claude/projects/…`（续接要用） |

`list` 和 `show` 只读数据目录，不需要写权限。策略不能放行时，卡在第一个要写数据目录的命令上，报错会带路径。

## Claude 执行方的隔离（主窗口不是 Claude 时）

Claude 执行方只做只读审核，靠的是参数组合，不是系统沙箱：

- `--safe-mode`、`--setting-sources ""`、`--strict-mcp-config`：不加载 CLAUDE.md、skills、插件、hooks、MCP（含 claude.ai 连接器）和设置文件。
- `--tools Read,Grep,Glob` + `--allowedTools Read,Grep,Glob` + `--permission-mode dontAsk`：只能读（可以读项目外的附件副本），不能写、不能执行命令。
- 走订阅登录（不用 `--bare`）。

已实测（claude 2.1.316）：项目 hook、项目 MCP、CLAUDE.md 都不触发；写文件、执行命令被拒；能读项目外文件；续接 ID 不变。

限制：

- 只在已验证的版本范围（2.1.x，≥ 2.1.316）启用；版本不符时 `doctor` 报问题，send 报 `worker_unavailable`。重新实测后可在配置里给这个执行方加 `"allow_unverified_version": true`。
- 企业托管策略（管理员下发的 hooks / MCP / 辅助命令）不受这些参数控制。本地发现托管配置文件就拒绝启用；**服务器下发的策略本地检测不到**，如果你的组织有这类策略，要自己确认。
- 用户级 hook 的隔离来自 `--safe-mode` 和 `--setting-sources ""`，没有在真实用户配置上做过阳性对照（不能改你的 `~/.claude`）。

## 其他宿主

原则相同：显式传 `--host <名字>`；能后台运行就后台运行，结束后读 final 回执；不能后台就前台等待。宿主不支持会话 ID 时省略 `--host-session`，靠对话里记下的 run_id 续接。
