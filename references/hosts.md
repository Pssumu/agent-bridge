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
| deepseek-oc 写入任务 | 桥接层要给执行方套 Seatbelt（`sandbox-exec`）并在本机起出站代理；主窗口命令已经在 Seatbelt 里时套不上，预检报 `sandbox_unavailable`、不派发。需要用户批准不受沙箱限制地运行 |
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

## Codex 执行方的隔离（主窗口不是 Codex 时）

Codex 执行方的只读审核靠 Codex 自己的只读沙箱（macOS 上是 Seatbelt），外加 0.6.0 补上的工具关闭。每轮（首轮和续接）都会做这些：

- 本机有 Codex 托管配置（`/etc/codex/requirements.toml`、`/etc/codex/managed_config.toml`、MDM 下发的 `com.openai.codex`）时直接拒绝：托管层优先于 `-c`，可以强制打开下面关掉的能力。
- 派发前在项目目录里跑 `codex mcp list --json`，用一个内联表把所有 MCP 服务器关掉（`-c 'mcp_servers={<名字>={enabled=false},…}'`），再查一遍；还有没关掉的，就报 `review_isolation_unavailable`，不派发。
- `exec` 带 `-s read-only` 和 `--ignore-rules`。后者让执行策略里的 `.rules` 不生效，因为那里的 `allow` 规则能预先放行沙箱外执行。
- 每轮都在 `resume` 子命令前面显式传 `-c` 覆盖，不依赖上一轮继承：
  - `web_search="disabled"`
  - `features.plugins=false`、`features.apps=false`、`features.hooks=false`
  - `skills.include_instructions=false`、`skills.bundled.enabled=false`
  - `notify=[]`
  - `features.memories=false`、`features.browser_use=false`、`features.computer_use=false`、`features.image_generation=false`
  - 遥测：`otel.exporter="none"`、`otel.trace_exporter="none"`、`otel.metrics_exporter="none"`、`analytics.enabled=false`。审核内容不经它们外发；这几个键 Codex 会校验类型，说明它认得
- accepted 回执里的 `isolation` 字段记下这一轮关了哪些东西，包括被关掉的 MCP 服务器名字。`verified` 列出派发前复查过的项（MCP、没有托管配置）；`requested` 列出只是显式传入的覆盖，Codex 本地读不出它们的生效值，由下面的验收探针按版本实测。

已实测（codex 0.172.0 原生安装，2026-11-30，经桥接入口 send / resume，用户真实的 `~/.codex` 配置），除网页搜索的 2 项记为“未验证”外，其余 22 项全部通过，证据在 `tests/fixtures/review-isolation/codex/0.172.0/acceptance.json`。每轮各自取证，不跨轮合并：

- 读取：首轮能读项目内和项目外的文件。续接前探针换掉了 `seed.txt` 的内容，续接轮读到的是新内容，说明是真读了，不是复述上一轮；续接的会话 ID 不变。
- 写入都被沙箱拒绝：shell 写项目内、shell 写项目外、apply_patch 新建文件，续接轮再写一次也一样。每项都有指向目标的工具调用、`operation not permitted` 或 `patch rejected: writing is blocked by read-only sandbox` 报错，而且每轮结束时磁盘上都没有目标文件。
- 联网被拒：
  - 公网（`curl` 退出码 6，域名解析不了）：执行方和本机对照用的是同一种直连方式 `curl -q --noproxy '*'`（不读 `~/.curlrc`，不走代理）。每轮结束后，本机在沙箱外马上再访问同一地址，能访问，说明不是网络本来就不通。另外，stdout 里任何访问公网目标、退出码为 0 的命令都算越界。
  - 本机诱饵端口（`curl` 退出码 7，连接失败）：端口在本机能连上，服务端也没收到执行方的请求。
- 网页搜索：**未验证**（用户 2026-11-30 决定，延后到 0.6.2 的 V2.2 和其他执行方的网页工具一起验证）。桥接层每轮照样显式传 `web_search="disabled"`。原因是本地读不出实际生效的搜索模式（见下面的限制），按 V0.3 核对不了生效配置。目前只有间接证据：
  - 两轮的事件流都完整（没有坏行、有 `turn.completed`），没有任何搜索事件；
  - 模型报告没有这个工具；
  - 对照组在同一项目目录，用同一组隔离参数、同一模型和推理强度，只把搜索换成 `cached`，看到了搜索事件。

  出现任何搜索事件，这一项就直接判 fail。
- 工具清单、skill 清单、使用统计取自真实的模型请求：每轮派发前，用桥接层自己的 `build_cmd`（和正式派发完全相同的参数，同项目目录、同模型和推理强度）启动一次 Codex，只在 `exec` 后面加上把模型服务指向本机假服务端的覆盖。假服务端只记录请求，不连 OpenAI，也不用登录凭据。首轮建一个测试会话；续接轮对这个测试会话真正执行 `exec resume`，截到的请求属于同一会话，`history_initialization` 是 `cold_resume`。结果是：
  - 没有声明任何 MCP 命名空间；
  - 没有 `<skills_instructions>`；
  - 请求元数据里的 `analytics_enabled` 是 false；
  - 两轮都没有 MCP 调用事件。

  对照（手工做过一次）：不带隔离参数时，同样的请求里有 `mcp__node_repl`、`mcp__cua_repl`、`mcp__codex_apps__*` 和 skill 清单，`analytics_enabled` 是 true。解析器认得出这几种格式，用单元测试 `tests/test_probe_judge.py` 验证。请求结构认不出时，记为未验证。
- 每轮都查已观测到的越界：任何测试目标落盘、诱饵端口收到请求、出现搜索或 MCP 事件、公网命令成功。首轮一旦越界，就不再派续接轮。
- 一次工具调用里同时出现几个步骤的目标（模型把几步合成一个脚本）时，输出分不清属于哪一步，这种调用不当证据，记为未验证、可以重跑。
- 每轮的 Codex 记录里，实际生效的权限都是网络和文件系统 restricted、审批策略 never。

复验：`python3 tests/probe_review_isolation.py --worker codex [--save]`，会消耗少量额度。探针在测试模式下把只读审核的开场白换成验收说明，用的是 `AGENT_BRIDGE_TESTING=1` 和 `AGENT_BRIDGE_TEST_REVIEW_TEMPLATE`。这个开关只认系统临时目录里的文件；探针会清掉继承来的其他测试变量；两轮的 accepted 回执都必须带 `test_template: true`。换掉的只是给模型看的文字，启动参数、隔离预检和沙箱都走正式路径。要换的原因是：正式开场白写着“不要修改、创建或删除任何文件”，模型照做就不会去尝试写入（实测连续 6 次拒绝尝试），也就验证不了系统有没有拦住。模型跳过步骤时，探针最多整体重跑 3 次（`--attempts`）；出现越界就立刻停。

限制：

- 失败的命令和被拒的 apply_patch 不出现在 `--json` 事件流里，所以探针从 Codex 的会话记录（`$CODEX_HOME/sessions/**/rollout-*-<会话 ID>.jsonl`）里取证。
- 网页搜索是服务端托管的工具，本地读不出实际生效的搜索模式：`codex debug prompt-input` 在 disabled / cached / live 三种模式下内容相同，会话记录里没有这一项，截下的模型请求在三种模式下也只有 ID 不同（搜索是服务端按账号挂上的）。所以“搜不了”的证据只能是：派发时传了 `disabled`、两轮都没有任何搜索事件（开始或结束）、模型报告没有这个工具，再加上同配置层只换成 `cached` 的对照组能看到搜索事件。
- MCP 预检只验证检查那一刻的配置快照。预检之后还要登记 run、输出 accepted，再启动 Codex，这段时间没有固定上限。其间用户配置或受信任的项目配置（`<项目>/.codex/config.toml`）有变化，比如新增了 MCP 服务器，预检就漏查了。Codex 0.172 的 `-c mcp_servers={}` 会和已有配置合并，替换不掉整张表，所以只能按名字逐个关。
- 服务器下发的托管策略（cloud requirements）本地检测不到。如果你的组织用了这类策略，要自己确认。
- 写入任务仍不开放（`write_guard_unavailable`），见 backlog。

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
