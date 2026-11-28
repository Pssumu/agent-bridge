# 主窗口：怎么调用、怎么等待

每个主窗口的记录各管各的：run 记下是哪个主窗口建的，**不能跨主窗口续接**（`host_mismatch`），“最近有别的对话”的提醒也只看同一个主窗口。主窗口名只认显式的 `--host`（其次是环境变量 `AGENT_BRIDGE_HOST`，再默认 `claude`），不会根据环境变量去猜。两者都没写、环境里却有别的主窗口的标记（如 `CODEX_THREAD_ID`）时报 `host_required`，不会默认成 claude；默认成 claude 时回执的 `warnings` 里会提醒。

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
| `send` / `resume` / `clean` | 写数据目录（会话锁、`sessions.json`、run 目录）；写不进去时报 `data_dir_unwritable`，什么都不派发 |
| deepseek-oc 写入任务 | 桥接层要给执行方套 Seatbelt（`sandbox-exec`）并在本机起出站代理；主窗口命令已经在 Seatbelt 里时套不上，预检报 `write_guard_unavailable`、不派发。需要用户批准不受沙箱限制地运行 |
| 派给 codex 执行方 | Codex 执行方要自己套一层只读 Seatbelt；主窗口命令已经在 Seatbelt 里时套不上（实测退出码 71），预检报 `sandbox_unavailable`、不派发。这种情况下 Codex 不会报错，只会在回复里说命令没跑起来，所以只能靠派发前预检 |
| 启动 claude / opencode | 执行外部程序、联网 |
| Claude 执行方保存会话 | Claude 自己写 `~/.claude/projects/…`（续接要用） |
| DeepSeek（dsh）执行方启动 | 写 `~/.dsh`（headless 每次启动都会重写 `~/.dsh/profiles/headless/cordis.yml`，并保存会话）；没有写权限时报 `EPERM … cordis.yml`，看起来像配置错误，其实是沙箱拦截 |

`list`、`show`、`find` 只读数据目录，不需要写权限。策略不能放行时，卡在第一个要写数据目录的命令上，报错会带路径。

## Claude 执行方的隔离（主窗口不是 Claude 时）

Claude 执行方做只读审核和写入任务，靠的是参数组合，不是系统沙箱：

- `--safe-mode`、`--setting-sources ""`、`--strict-mcp-config`：不加载 CLAUDE.md、skills、插件、hooks、MCP（含 claude.ai 连接器）和设置文件。
- 只读审核：`--tools Read,Grep,Glob` + `--allowedTools Read,Grep,Glob` + `--permission-mode dontAsk`：只能读（可以读项目外的附件副本），不能写、不能执行命令。
- 写入任务：0.5.0 不开放（报 `write_guard_unavailable`），0.5.1 改为系统级写入保护后再开放。
- 走订阅登录（不用 `--bare`）。

已实测（claude 2.1.316）：项目 hook、项目 MCP、CLAUDE.md 都不触发；写文件、执行命令被拒；能读项目外文件；续接 ID 不变。

限制：

- 只在已验证的版本范围（2.1.x，≥ 2.1.316）启用；版本不符时 `doctor` 报问题，send 报 `version_unverified`，读不出版本报 `version_probe_failed`。重新实测后可在配置里给这个执行方加 `"allow_unverified_version": true`（只放行读得出版本、但没验证过的；读不出版本的放行不了）。
- 企业托管策略（管理员下发的 hooks / MCP / 辅助命令）不受这些参数控制。本地发现托管配置文件就拒绝启用；**服务器下发的策略本地检测不到**，如果你的组织有这类策略，要自己确认。
- 用户级 hook 的隔离来自 `--safe-mode` 和 `--setting-sources ""`，没有在真实用户配置上做过阳性对照（不能改你的 `~/.claude`）。

## DeepSeek（dsh）执行方的隔离

`deepseek` 默认走 DeepSeek 官方 harness 的 headless 模式（`dsh --profile headless --json`）：

- 只读审核用 read-only 预设（写入任务 0.5.0 不开放，报 `write_guard_unavailable`），并加 `--approval-policy never`（headless 没有批准通道，需要升级的操作直接拒绝）。macOS 上由 Seatbelt 系统沙箱执行：read-only 禁止一切写入；workspace-write 只能写项目目录和系统临时目录。读不受限制。
- 每轮生成一个 patch 覆盖层（在 run 目录的 `rounds/NN/dsh.patch.yml`），关掉执行命令、后台任务、联网搜索和抓取、子 agent、agent-team、workflow / PTC、skills、项目里的 AGENTS.md、MCP 资源，只留文件读写、搜索、工作目录和 todo 工具。
- 认证：headless 不读桌面版的登录，只读 `DEEPSEEK_API_KEY`（环境变量、`<项目>/.env`、`~/.dsh/.env`）。没有时报 `MISSING_CREDENTIAL`。
- 只在已验证的版本范围（0.2.x，≥ 0.2.2-rc.5，预发行按语义化版本比较）启用。`allow_unverified_version` 放行的旧版本只用 `DSH_PERMISSION_MODE`，不传命令行开关。

已实测（dsh 0.2.2-rc.5）：只读时写文件被沙箱拒绝、没有命令和联网工具、能读项目外文件、不读项目的 AGENTS.md；续接记得上一轮内容。

## 其他宿主

原则相同：显式传 `--host <名字>`；能后台运行就后台运行，结束后读 final 回执；不能后台就前台等待。宿主不支持会话 ID 时省略 `--host-session`，靠对话里记下的 run_id 续接。

## OpenCode（deepseek-oc）执行方

- 只读审核：0.4.0 起只在已实测的 headless 发行线（1.19.x，≥ 1.19.6）启用，靠 OpenCode 的工具权限（不是系统沙箱），不同发行线的权限配置语义可能变化。版本不符报 `version_unverified`；重新实测后可以加 `"allow_unverified_version": true`。
- 写入任务（0.5.0 起）：桥接层 Seatbelt 系统沙箱 + 出站代理，在专用状态目录 `<数据目录>/agent-state/opencode` 里运行，第一次要用户本人登录（`opencode_login_required`）。只在实测验收过的 1.19.6 / arm64 上启用，`allow_unverified_version` 管不到。边界、实测和已知限制见 `implement.md`。
