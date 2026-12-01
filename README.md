# agent-bridge

**当前版本：0.6.0**

在一个 agent（**主窗口**）里聊天时，把任务交给本机另一个 agent（**执行方**），并在同一对话里拿回结构化结果。它像一个本机信箱：主窗口写好请求、派出去、等执行方交差，再把回复汇报给你；同一话题可以多轮续接同一个执行方会话。

> **平台说明：写入任务只适用于 macOS。**
> 0.5.0 的写入保护靠 macOS 内核的 **Seatbelt 沙箱**（`sandbox-exec`）强制执行。Linux 没有 Seatbelt，只能做只读审核；不支持 Windows。保护装不上时直接拒绝派发，绝不退回无保护运行。

## 功能一览

| 功能 | 说明 |
|---|---|
| 两个主窗口 | Claude Code、Codex 都能当主窗口，可同时启用，共用一份 skill、配置和数据目录，记录互不干扰。在 Claude 里派 Codex / DeepSeek，在 Codex 里派 Claude Code / DeepSeek；不会派给自己 |
| 四个执行方 | `codex`（Codex CLI）、`claude`（Claude Code）、`deepseek`（DeepSeek 官方 harness `dsh`）、`deepseek-oc`（DeepSeek 经 OpenCode） |
| 只读审核 `review` | 所有执行方都支持：读整台电脑上你有权限读的文件，不能写。回复按固定格式返回（结论、问题清单等），桥接层校验 |
| 受限写入 `implement` | 读不限，写只限你批准的一个目录，由 Seatbelt 强制（详见下一节）。0.5.0 只开放 `deepseek-oc` |
| 多轮续接 | `resume` 接着同一个执行方会话继续；`find` / `list` 按主窗口会话找回旧话题；找不回、或同一项目最近有别的对话时先问你（退出码 3），不会自动新开 |
| 附件 | docx 用 pandoc 转成 Markdown（保留修订和批注），md / txt / csv / json 等直接复制，pdf 传原路径；派发前先检查能不能读 |
| 结构化回执 | 每轮保存请求、提示词、原始输出和回复；`show` 查看。写入任务另有实测的文件变化清单（新增 / 修改 / 删除） |
| 安全底线 | 只在你明确要求时派发；失败、超时不自动重试；执行方的意见先汇报给你，不直接照改；请求里不放密钥 |
| 运维 | `setup` 首次设置，`doctor` 检查环境和每个执行方能做什么，`clean` 清理附件副本，`release` 解除清理记录 |

核心机制参考 [Orca](https://github.com/stablyai/orca)（MIT 许可证）的 agent 协作方式：“信箱 → 开场白 → 叫醒 → 交差”，对应关系见 [docs/design.md](docs/design.md)。

## 0.5.0：写入任务与 Seatbelt 沙箱

0.5.0 重做了写入任务。目标是：执行方能改你指定目录里的代码，但碰不到这个目录以外的东西，而且这件事由操作系统内核保证，不靠执行方自觉。

**适用范围（全部满足才能派发）**

- macOS（有 `sandbox-exec`），Apple Silicon（arm64）；
- 执行方 `deepseek-oc`，OpenCode 1.19.6，`deepseek/…` 模型；
- 你本人已在 agent-bridge 专用的 opencode 状态目录里登录过（`doctor` 的 `write_state.logged_in`）。

其他执行方：Claude Code 的写入任务计划在 0.5.1 开放；Codex 暂停（它自带的沙箱只保护顶层 `.git`，又能执行命令）；dsh 以后再开放。这些执行方在 0.5.0 里只做只读审核。

**保护了什么**

- **只能写三个地方**：你批准的 `--project` 目录、本轮临时目录、opencode 自己的状态目录。项目外的文件改不了，内核直接拒绝。
- **git 元数据不能写**：`.git`、hooks、配置文件、include 的配置、worktree 的 gitdir / commondir 都在拒写清单里；执行方停下后再比对一次，有变化或确认不了时回执带警告。
- **不能执行命令、不能派子任务**：执行方没有 bash 等工具，只能读写文件（这一条由 opencode 的工具权限关闭，其余各条由 Seatbelt 和桥接层强制）。
- **网络只连一个地方**：经桥接层的出站代理，只放行 `api.deepseek.com:443`。
- **派发前预检**：沙箱套不上、目录里有和外面共用的硬链接、目录超过 30 万个文件、git 元数据保护不了、系统里有 opencode 托管配置——任何一项不满足都拒绝派发。
- **写入任务全局串行**：同一个数据目录下同时只跑一个写入任务。

可写目录不能是根目录、主目录或它们的上级，也不能是数据目录或在 git 元数据里面。完整说明和已知限制见 [references/implement.md](references/implement.md)。

**各平台能做什么**

| 平台 | 只读审核 | 写入任务 |
|---|---|---|
| macOS（Apple Silicon） | ✅ 全部执行方 | ✅ 仅 `deepseek-oc`，Seatbelt 强制 |
| macOS（Intel） | ✅ 全部执行方 | ❌ 未验收 |
| Linux | ✅ 全部执行方 | ❌ 没有 Seatbelt |
| Windows | ❌ 不支持 | ❌ 不支持 |

## 安装

必需：git、Python 3.9+，仅支持 macOS / Linux（写入任务只支持 macOS；不支持 Windows）。选装：各类 agent（Claude Code、Codex CLI、接 DeepSeek 的 [OpenCode](https://opencode.ai)），按需要装；docx 附件需要 [pandoc](https://pandoc.org)。

> **新设备部署：** 先读 [INSTALL.md](INSTALL.md)（所需工具清单、检查命令、官方安装方式，以及哪些步骤必须由用户本人完成）。agent 代为部署时，应先运行 `./install.sh --check`，把缺失的工具告诉用户并征得同意后再安装。

```bash
./install.sh
```

默认会：

- 把 skill 复制到 `~/.agents/skills/agent-bridge`（Codex 读这里）；
- 在 `~/.claude/skills/agent-bridge` 建软链接（Claude Code 读这里）；
- 把命令链接到 `~/.local/bin/agent-bridge`；
- 进入交互式首次设置。

装到别的位置：

```bash
./install.sh --skills-dir <skill目录> --link-to <宿主skills目录> --bin-dir <命令目录> --data-dir <数据目录>
```

开发时用 `--mode link`，skill 目录直接链接到本仓库，改代码立即生效。验收新版本时可以用 `--name agent-bridge-dev` 加临时目录装一份不同名的副本，不影响正式版。

## 首次设置

`agent-bridge setup` 一次问完，写进 `~/.config/agent-bridge/config.json`（可用环境变量 `AGENT_BRIDGE_CONFIG` 改位置），以后不再询问：

| 项目 | 默认 |
|---|---|
| 数据目录（全部通信记录） | **必问**；回车采用 `~/.agent-bridge`（Finder 中隐藏），可改为如 `~/Documents/agent-bridge-data` |
| 主窗口 agent | claude（可多选，如 claude,codex） |
| 每个主窗口的默认执行方 | 全局默认会派给自己时自动换一个（如 codex→claude） |
| 执行方 agent、路径 | 自动探测 |
| 每个执行方的默认模型、推理强度 | 读执行方自己的默认设置 |
| 每个执行方的分工说明 | 空（由你填写，skill 不预设） |
| 附件副本清理 | 手动（`manual`）；可选自动（`auto` + 保留天数） |
| **默认超时** | **20 分钟** |
| 同项目最近有别的对话时先问你 | 12 小时内（0 关闭） |

改设置：`agent-bridge setup --force`。检查环境：`agent-bridge doctor`。

数据目录的优先级：`--data-dir` > 环境变量 `AGENT_BRIDGE_HOME` > 配置里的 `data_dir` > `~/.agent-bridge`。

## 怎么用

在主窗口里直接说，例如“让 Codex 审一下这个计划”。agent 会写好请求、在后台派发、结束后汇报。也可以手动：

```bash
agent-bridge send --project ~/proj --request-file plan.md --attach 大纲.docx
agent-bridge resume --run <run_id> --request-file round2.md
agent-bridge show --run <run_id>
agent-bridge list
```

单次换模型：`--model gpt-6.2-sol --effort xhigh`。指定执行方：`--worker deepseek`（默认用这个主窗口的 `default_worker_by_host`，再退到全局 `default_worker`）。主窗口：`--host claude|codex`（见 SKILL.md）。

| 执行方 | adapter | 只读怎么保证 | 回复格式 |
|---|---|---|---|
| codex | codex | Codex 系统级只读沙箱（`-s read-only`） | Codex 按 schema 强制输出 |
| deepseek | dsh | DeepSeek 官方 harness 的 read-only 预设（macOS 上是 Seatbelt 系统沙箱，禁止一切写入）；另用 patch 关掉命令、联网、子 agent | 格式要求写进请求，桥接层校验，不合格记为失败 |
| deepseek-oc | opencode | 临时只读 agent：默认全部拒绝，只放开 read/grep/glob/list；不是系统沙箱 | 同上 |
| claude | claude | `--safe-mode` 等参数关闭 hooks / MCP / CLAUDE.md，只给 Read/Grep/Glob，`dontAsk` 拒绝其余；不是系统沙箱，见 `references/hosts.md` | `--json-schema` 强制输出 |

写入任务（`--task implement`）只有 deepseek-oc 可用：桥接层给 opencode 套 Seatbelt，只能写 `--project`、本轮临时目录和它自己的状态目录，不能写 git 元数据，不能执行命令，网络只能经桥接层的出站代理连 `api.deepseek.com`。见 `references/implement.md`。

## 规则

- 只在你明确要求时派发。
- 只读：执行方可以读整台电脑上你有权限读的文件，但不能写。
- 同一对话里，同一执行方 + 同一任务类型续接同一个执行方会话；找不回时先问你，不会自动新开。
- 每个话题属于发起它的主窗口，不能从另一个主窗口续接。
- 写入任务（`--task implement`）只能写你批准的 `--project` 目录，由系统沙箱强制；保护装不上就拒绝，不会退回无保护运行。改了什么由 agent-bridge 实测核对。
- 失败、超时不自动重试，由你决定。
- 执行方的意见先汇报给你，不会直接照改。

## 数据目录

```
<数据目录>/
  sessions.json                   主窗口会话 → run
  runs/<时间>-<话题>-<随机>/
    meta.json                     状态、执行方会话 ID、模型、轮次
    inputs/                       附件 Markdown 副本（可清理）
    rounds/NN/                    request.md prompt.md stdout.jsonl stderr.log reply.json reply.md
  agent-state/opencode/           opencode 写入任务的专用状态（登录、会话数据库、日志），0700
```

清理附件副本：`agent-bridge clean [--older-than 30d] [--run <id>] [--dry-run]`。只删 `inputs/`，记录和回执保留。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

使用假的 Codex / OpenCode / Claude（`tests/fake_*.py`），不消耗额度。

## 从 0.5.0 升级到 0.6.0、回退

0.6.0 修补 0.5.0 的 Codex 只读审核隔离缺口。数据格式向后兼容（每轮新增 `isolation`），0.5.0 能 `list` / `show` 0.6.0 的记录。

行为变化（升级前请知悉）：

- **Codex 只读审核每轮都在请求里禁用网页搜索，实际是否生效还没验证**。0.5.0 没有显式关闭，Codex 会沿用你配置里的 `web_search`（本地会话默认是缓存搜索），所以 0.5.0 的 Codex 审核可能已经能搜索。0.6.0 每轮都显式传 `web_search="disabled"`。不过 Codex 本地读不出实际生效的搜索模式，这一项的关闭**还没验证**（实测两轮都没有搜索事件，但只是间接证据），延后到 0.6.2 和其他执行方一起验证，详见 `references/hosts.md`。
- **Codex 只读审核和写入任务用同一套关闭逻辑**：关插件、apps、hooks，内联表禁用全部 MCP（派发前在项目目录里读出生效的 MCP 再复查），不列出 skill 清单、不用内置 skill，清空 `notify`，关浏览器 / computer-use / 生成图片 / 记忆，关 OpenTelemetry 导出和使用统计，并用 `--ignore-rules` 不加载 execpolicy `.rules`（其中的 `allow` 规则能预先放行沙箱外执行）。确认不了 MCP 都已关闭，或本机有 Codex 托管配置（`/etc/codex/requirements.toml`、`/etc/codex/managed_config.toml`、MDM 的 `com.openai.codex`）时，报 `review_isolation_unavailable`、不派发。
- accepted 回执新增 `isolation`，写明本轮关闭了什么：`verified` 是派发前复查过的（MCP、没有托管配置），`requested` 是显式传给 Codex 的覆盖（Codex 本地读不出它们的生效值，由验收探针按版本实测）。
- Codex 执行方不列出 skill 清单、不启用内置 skill（实测模型看到的输入里没有 skill 清单）；需要某个 skill 时把 `SKILL.md` 随请求附上，写法见 `references/send-review.md`。
- **Codex 改用官方原生安装**（见 `INSTALL.md`），不再需要 Node.js。

从 npm 版 Codex 迁移（登录在 `~/.codex`，不用重新登录）：

1. 原生安装：`curl -fsSL https://chatgpt.com/codex/install.sh | sh`（或 `brew install --cask codex`）。
2. `which -a codex`、`codex --version`：确认原生版排在 PATH 前面，版本 ≥ 0.172.0。
3. `npm uninstall -g @openai/codex`。
4. 重新登记 Codex 路径：`agent-bridge setup --non-interactive --force --workers codex --bin codex=<原生版路径>`（路径取第 2 步 `which codex` 的结果，例如 `~/.local/bin/codex` 展开后的完整路径）。已有配置时不加 `--force` 会报 `already_configured`；不写 `--bin` 会沿用旧路径。原生版不依赖 node，`node_bin` 会清空。
5. 核对：配置文件（默认 `~/.config/agent-bridge/config.json`）里 `workers.codex` 的 `bin` 是新路径、`node_bin` 是 `null`；`agent-bridge doctor` 里 codex 的版本是 `ok`、预检是 `ok`（doctor 不显示路径）。

升级：做完和 0.5.0 相同的升级前检查（见下一节）后 `./install.sh --mode copy --no-setup --force` → `agent-bridge doctor`。

回退到 0.5.0（tag：`v0.5.0`）：重新安装 0.5.0，配置和数据目录不用动。回退后 Codex 只读审核回到 0.5.0 的隔离（网页搜索沿用你的配置）。要回退到 npm 版 Codex：`npm install -g @openai/codex@0.172.0`，再 `agent-bridge setup --non-interactive --force --workers codex --bin codex=<npm 版 codex 的完整路径>`（setup 会按新路径找回 `node_bin`），按上面第 5 步核对。

## 从 0.4.0 升级到 0.5.0、回退

0.5.0 重做了写入任务：读不限，写只限你批准的一个目录，由系统级沙箱强制。只读审核的行为不变。数据格式向后兼容（run 记录新增 `write_scope`，每轮新增 `write_guard`、`git_metadata`），0.4.0 能 `list` / `show` 0.5.0 的记录。

行为变化（升级前请知悉）：

- **写入任务只有 deepseek-oc 可用**，而且只在 macOS、opencode 1.19.6 / arm64、`deepseek/…` 模型上。claude 的写入任务要到 0.5.1；codex 的写入任务暂停（它自带的沙箱只保护顶层 `.git`，又能执行命令）；dsh 以后再开放。这个版本不开放写入的执行方在建 run 之前就报 `write_guard_unavailable`。
- **Linux 只能只读审核**；不支持 Windows。
- **opencode 写入任务换了状态目录**：在 `<数据目录>/agent-state/opencode` 里运行，不再用你平时的 opencode 数据；第一次要你本人登录（`opencode_login_required` 会给出命令，`doctor` 的 `write_state` 显示是否已登录）。0.4.0 建的 opencode 写入 run 续接不了（`session_state_unavailable`），要新开。
- **写入任务全局串行**：同一个数据目录下同时只有一个写入任务（以前按目录加锁）。
- **可写目录更严**：只能一个 `--project`，不能是根目录、主目录或它们的上级、数据目录（`project_not_allowed`），也不能在 git 元数据里面（`write_guard_unavailable`）；续接时目录被改名、移动、替换报 `write_scope_changed`。
- 新的派发前拒绝：目录里有和外面共用的硬链接、目录超过 30 万个文件、git 元数据保护不了、系统里有 opencode 托管配置。
- 执行方停下后比对 git 元数据，有变化或确认不了时 final 带 `git_metadata_changed` / `git_metadata_unverified` 警告。
- `doctor` 显示每个执行方的 `write_guard`（声明的保护后端）和 `implement`：`unavailable`（这个版本不开放）、`blocked`（现在就能确定派不出去，原因在 `write_state.blockers` 和 notes 里，例如不是 macOS、没登录）、`needs_project_check`（已知条件都满足，派发时还要按模型和可写目录预检，预检没过会留下 `not_dispatched` 的 run）。只有 `needs_project_check` 才把 implement 列进 `available_tasks`。
- 已知限制见 `references/implement.md` 末尾。

升级前检查（升级和回退都要做）：

1. 暂停所有派发。
2. `agent-bridge list --limit 1000`（默认只显示最近 10 条；run 很多时加大数字，直到列出的少于这个数）：确认没有 `accepted` / `running` 的 run，也没有带 `cleanup_pending` 的 run（有就先核实进程已停，再 `release`）。
3. 看输出里的 `unreadable`：有读不了的 run 记录时先告诉用户、由用户处理，不要自己删。
4. 备份配置和数据目录。

升级：上面检查都通过后 `./install.sh --mode copy --no-setup --force` → `agent-bridge doctor`。

**0.4.0 和 0.5.0 不要同时对同一个数据目录做写入任务**：0.4.0 不认全局写入锁，也不套系统沙箱。升级后旧版本只能用来只读。

回退到 0.4.0（tag：`v0.4.0`）：做完同样的检查后重新安装 0.4.0，配置和数据目录不用动（0.4.0 会忽略新字段）。回退后：

- 写入任务回到 0.4.0 的工具权限隔离（不是系统沙箱）。
- 0.5.0 的写入 run 在 0.4.0 里只能 `list` / `show`：它们的执行方会话在专用状态目录 `agent-state/opencode` 里，0.4.0 用的是你平时的 opencode 数据，续接找不到这些会话。要继续这些会话，就重新装回 0.5.0（`agent-state/` 要留着，不要删）。

## 从 0.3.1 升级到 0.4.0、回退

0.4.0 重写了执行方的进程管理和接入方式（公共进程运行器、执行方注册表、agent 身份），数据格式向后兼容：
新字段都是追加的（run 记录里的 `agent`；每轮的 `stop_reason`、`cleanup`、`cleanup_pending` / `cleanup_released`；配置里执行方的 `agent`），0.3.1 能 `list` / `show` / `find` / `resume` 0.4.0 产生的记录。

行为变化（升级前请知悉）：

- **版本门槛收紧**：`allow_unverified_version` 只放行读得出版本、但没验证过的版本；读不出版本（`version_probe_failed`）一律拒绝。以前 Claude 执行方开了覆盖时，读不出版本也放行，现在不再放行。版本问题的错误码从 `worker_unavailable` 改为 `version_unverified` / `version_probe_failed`。
- **OpenCode（deepseek-oc）新增硬门槛**：只放行实测过的 1.19.x（≥ 1.19.6），其他版本需要 `allow_unverified_version`。
- Codex：低于 0.172.0 拒绝（覆盖也放行不了）；更新的版本照常派发，accepted 里提醒。dsh：0.2.x 且 ≥ 0.2.2-rc.5。
- 启动不了的可执行文件在派发前就被拦下（以前是 accepted 之后报 `launch_failed`）。
- 执行方进程停不干净时留下清理记录，续接报 `cleanup_unconfirmed`，要用户核实后 `agent-bridge release --run <id> --marker <标记>`；写入任务按目录加锁。
- 输出上限：stdout / stderr 各 8 MiB、单行 2 MiB（实测最长的 Codex 审核约 317 KB、单行约 54 KB）；超限报 `output_limit_exceeded`。
- 合法 JSON 但不是对象的输出行一律忽略（以前 Codex / OpenCode 会记成 `reader_failed`）；stdout.jsonl 按原始字节保存。
- “不派给自己”按实际启动的 agent 程序判断，配置里执行方的 `agent` 必须和它的 adapter 一致。
- Claude 执行方新增写入任务（`--task implement`，主窗口不是 Claude 时）：只放开 Edit / Write，预先批准只限项目目录，没有 Bash；见 `references/implement.md`。

升级：暂停派发、确认 `list` 里没有运行中的 run → 备份配置和数据目录 → `./install.sh --mode copy --no-setup --force` → `agent-bridge doctor`（会显示每个执行方的版本状态和隔离机制）。

回退到 0.3.1（rollback tag：`pre-phase2`）：**先处理完所有未解除的清理记录**（`list` 里带 `cleanup_pending` 的 run：核实进程已停后 `release`）——0.3.1 不认这些记录，会直接续接，可能和还没停的执行方同时跑。然后确认没有遗留的执行方进程，重新安装 0.3.1，配置和数据目录不用动（0.3.1 会忽略新字段；setup 写进配置的 `agent` 字段旧版也会忽略）。

## 从 0.2.0 升级、回退

0.3.0 的数据格式和 0.2.0 兼容：`sessions.json` 版本、绑定键格式、run 目录结构都没变，只在配置里新增了可选字段（`default_worker_by_host`、`claude` 执行方）。0.2.0 能 `list` / `show` 0.3.0 产生的记录，但读到 0.3.0 的配置时 `doctor` 会报“不支持的执行方类型：claude”，所以回退时要连配置一起恢复。

0.3.1 只修 bug，数据格式和 0.3.0 兼容：绑定键格式不变，只在每条绑定的值里多记 `host`、`session`、`worker`、`task` 字段（新版按字段查找，旧版只读 `run_id`，照样能读；但旧版的查找逻辑本身对带 `#` 的会话 ID 有歧义，新版不再接受这类会话 ID；没有字段的历史绑定要和 run 记录里的 `host_session` 对得上才算数，被新绑定挤掉的这类旧记录保存在 `sessions.json` 的 `displaced` 里）。行为变化：没写 `--host`、环境里却有 Codex 标记时报 `host_required`；数据目录写不进去报 `data_dir_unwritable`；派给 codex 前会预检嵌套沙箱；`show` 只展示记录里已确认完成的轮次。回退到 0.3.0 只需重新安装 0.3.0（rollback tag：`pre-phase1`），配置和数据目录不用动。

升级前：

1. 暂停两边的派发，确认 `agent-bridge list` 里没有 `accepted` / `running` 的 run。
2. 备份配置（`~/.config/agent-bridge/config.json`）、数据目录（整个复制一份快照）、已安装的 skill 目录。
3. `git checkout` 新版本后 `./install.sh --mode copy --no-setup --force`，再 `agent-bridge setup --force` 加上 codex 主窗口和 claude 执行方。

回退（只恢复桥接层状态；Codex / Claude / OpenCode 自己保存的会话历史不会回退）：

1. 同样先暂停派发、确认没有运行中的 run。
2. 把当前数据目录改名归档（保留查阅），把升级前的快照复制回原路径；附件副本的路径就还是对的。
3. 恢复升级前的配置备份。
4. 从 `v0.2.0` 安装：`git checkout v0.2.0 && ./install.sh --mode copy --no-setup --force`。如果当前是 link 模式，先删掉 skill 链接再装（0.3.0 的 install.sh 已修复这个问题，0.2.0 的没有）。
5. 检查 `~/.agents/skills/agent-bridge`、`~/.claude/skills/agent-bridge`、`~/.local/bin/agent-bridge` 指向的版本，跑 `agent-bridge --version` 和 `doctor`。

## 卸载

删除 skill 目录、各宿主 skills 目录里的软链接、`~/.local/bin/agent-bridge`，需要的话再删配置文件和数据目录。

## 扩展

新增执行方、主窗口、跨设备等见 [docs/extending.md](docs/extending.md)。

## 致谢

核心功能参考 [Orca](https://github.com/stablyai/orca)（Copyright (c) 2026 Lovecast Inc.，MIT 许可证）的 agent 间通信与协作设计：信箱存储消息、派任务时注入开场白、任务结束时叫醒协调方、执行方交差。agent-bridge 是按这一设计独立实现的，没有复制 Orca 的代码。

## 许可证

[MIT](LICENSE) © 2026 Pssumu
