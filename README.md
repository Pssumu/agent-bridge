# agent-bridge

**当前版本：0.6.1**

在一个 agent（**主窗口**）里聊天时，把任务交给本机另一个 agent（**执行方**），并在同一对话里拿回结构化结果。它像一个本机信箱：主窗口写好请求、派出去、等执行方交差，再把回复汇报给你；同一话题可以多轮续接同一个执行方会话。

> **0.6.1 起只有只读审核。** 执行方能读你有权限读的文件，不能写。0.4.0–0.6.0 的写入任务（经 OpenCode）已经移除，以后改由 DeepSeek 官方 harness（dsh）自己的沙箱承担写入，验收通过后再开放。

## 功能一览

| 功能 | 说明 |
|---|---|
| 两个主窗口 | Claude Code、Codex 都能当主窗口，可同时启用，共用一份 skill、配置和数据目录，记录互不干扰。在 Claude 里派 Codex / DeepSeek，在 Codex 里派 Claude Code / DeepSeek；不会派给自己 |
| 三个执行方 | `codex`（Codex CLI）、`claude`（Claude Code）、`deepseek`（DeepSeek 官方 harness `dsh`） |
| 只读审核 `--level review` | 读整台电脑上你有权限读的文件，不能写。回复按固定格式返回（结论、问题清单等），桥接层校验 |
| 能力说明 | `doctor` 和每轮回执都给出一行能力说明（能读什么、哪些工具关闭、哪些还没验证），同一套判定；用 `--require` 提出的能力要求不满足就拒绝，不悄悄降级 |
| 多轮续接 | `resume` 接着同一个执行方会话继续；`find` / `list` 按主窗口会话找回旧话题；找不回、或同一项目最近有别的对话时先问你（退出码 3），不会自动新开 |
| 附件 | docx 用 pandoc 转成 Markdown（保留修订和批注），md / txt / csv / json 等直接复制，pdf 传原路径；派发前先检查能不能读 |
| 结构化回执 | 每轮保存请求、提示词、原始输出和回复；`show` 查看 |
| 安全底线 | 只在你明确要求时派发；失败、超时不自动重试；执行方的意见先汇报给你，不直接照改；请求里不放密钥 |
| 运维 | `setup` 首次设置，`doctor` 检查环境和每个执行方能做什么，`clean` 清理附件副本，`release` 解除清理记录 |

核心机制参考 [Orca](https://github.com/stablyai/orca)（MIT 许可证）的 agent 协作方式：“信箱 → 开场白 → 叫醒 → 交差”，对应关系见 [docs/design.md](docs/design.md)。

## 安装

必需：git、Python 3.9+，仅支持 macOS / Linux（不支持 Windows）。选装：各类 agent（Claude Code、Codex CLI、DeepSeek Harness），按需要装；docx 附件需要 [pandoc](https://pandoc.org)。能力说明里的实测证据来自 macOS / Apple Silicon，其他平台上显示为“未验证”。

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
agent-bridge send --level review --project ~/proj --request-file plan.md --attach 大纲.docx
agent-bridge resume --run <run_id> --request-file round2.md
agent-bridge show --run <run_id>
agent-bridge list
```

`send` 必须写权限级别 `--level review`（本版唯一的级别），不写会退出码 3；续接沿用 run 的级别。`agent-bridge doctor` 列出每个执行方能做什么。

单次换模型：`--model gpt-6.2-sol --effort xhigh`。指定执行方：`--worker deepseek`（默认用这个主窗口的 `default_worker_by_host`，再退到全局 `default_worker`）。主窗口：`--host claude|codex`（见 SKILL.md）。

| 执行方 | adapter | 只读怎么保证 | 回复格式 |
|---|---|---|---|
| codex | codex | Codex 系统级只读沙箱（`-s read-only`） | Codex 按 schema 强制输出 |
| deepseek | dsh | DeepSeek 官方 harness 的 read-only 预设（macOS 上是 Seatbelt 系统沙箱，禁止一切写入）；另用 patch 关掉命令、联网、子 agent | 格式要求写进请求，桥接层校验，不合格记为失败 |
| claude | claude | `--safe-mode` 等参数关闭 hooks / MCP / CLAUDE.md，只给 Read/Grep/Glob，`dontAsk` 拒绝其余；不是系统沙箱，见 `references/hosts.md` | `--json-schema` 强制输出 |

## 规则

- 只在你明确要求时派发。
- 只读：执行方可以读整台电脑上你有权限读的文件，但不能写。
- 同一对话里，同一执行方续接同一个执行方会话；找不回时先问你，不会自动新开。
- 每个话题属于发起它的主窗口，不能从另一个主窗口续接。
- 失败、超时不自动重试，由你决定。
- 执行方的意见先汇报给你，不会直接照改。

## 已知限制（0.6.1）

| 限制 | 影响 | 安排 |
|---|---|---|
| 执行方不能写文件 | 只能做审核、复查、讨论；要执行方改代码时这个版本做不到 | 写入改由 dsh 自己的沙箱承担，验收后再开放（`docs/plans/backlog.md` L12） |
| 能力证据只认验收时的确切版本、macOS、Apple Silicon | 执行方自动更新（例如 Claude Code）、或在 Intel Mac / Linux 上，能力说明全部显示“未验证”，`--require` 被拒；普通派发照常 | 0.6.2 用 `verify-worker` 让你自己复验新版本（V2.1）；其他平台见 backlog L17 |
| Codex 只读审核的“网页工具”未验证 | 每轮都显式关闭网页搜索，但本地读不出是否真的生效 | 0.6.2 验证（V2.2）；在那之前需要查资料时，由主窗口查好再作为附件交给审核 |
| Codex 只读审核的“执行命令”未验证 | 只读沙箱里命令工具还在：写文件和联网被沙箱拒绝，只读命令能跑，但还没作为一项能力验收，不能用 `--require exec` | 0.6.2 单独验收（V2.3） |
| Codex 的 MCP 预检只看检查那一刻的配置 | 预检之后、Codex 启动之前改了配置（新增 MCP 服务器）会漏查 | 见 `references/hosts.md`；随 V2.1 的派发前复核一起看 |
| 服务器下发的托管策略（Claude、Codex）本地查不到 | 组织下发的 hooks / MCP 等可能不受桥接层的关闭参数控制 | 有这类策略时你要自己确认；本地托管配置文件存在时直接拒绝 |
| 按轮联网（`--network-rounds`）不支持 | 一律拒绝 | 0.6.3（V3.1、V3.2），有执行方通过读取边界验收才开放 |
| 客户端审批弹窗没有接入 | 联网这类需要你单独授权的派发，目前没有由客户端弹窗把关的入口 | 0.6.3 的联网授权入口一起设计，并实测 Claude Code / Codex 的审批行为（V3.1） |

## 数据目录

```
<数据目录>/
  sessions.json                   主窗口会话 → run
  runs/<时间>-<话题>-<随机>/
    meta.json                     状态、执行方会话 ID、模型、轮次
    inputs/                       附件 Markdown 副本（可清理）
    rounds/NN/                    request.md prompt.md stdout.jsonl stderr.log reply.json reply.md
  agent-state/opencode/           （0.6.0 及更早）opencode 写入任务的专用状态；0.6.1 不再使用，可以自己删掉
```

清理附件副本：`agent-bridge clean [--older-than 30d] [--run <id>] [--dry-run]`。只删 `inputs/`，记录和回执保留。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

使用假的 Codex / Claude / dsh（`tests/fake_*.py`），不消耗额度。

## 从 0.6.0 升级到 0.6.1、回退

0.6.1 做两件事：**移除写入任务和 OpenCode 执行方**，加上**权限级别和能力登记**。数据格式向后兼容（run 记录新增 `level`、`requirements`，每轮新增 `capabilities`），0.6.0 能 `list` / `show` 0.6.1 的记录。

行为变化（升级前请知悉）：

- **写入任务移除**：`--task implement`、OpenCode（`deepseek-oc`）执行方、外层 Seatbelt 写入沙箱和出站代理都删掉了。以后改由 DeepSeek 官方 harness（dsh）自己的沙箱承担写入，验收通过后再开放。
- **旧记录只能查看**：之前的写入 run 和 OpenCode 的审核 run 仍能 `list` / `show` / `find`（`find` 里标为不可续接，也不会挡住新话题）；`resume` 报 `unsupported_task`，什么都不改。遗留的清理记录仍可 `release`。
- **配置里的 OpenCode 执行方要处理**：`doctor` 会报出来，`send` 选到它时报 `unknown_adapter`，`setup --force` 也会拒绝并给出办法。二选一，都是一条命令：删掉（`agent-bridge setup --non-interactive --force --remove-worker deepseek-oc`，它是全局默认执行方时同一条命令里加 `--default-worker <另一个执行方>`）；或保留名字、改绑到 dsh（`agent-bridge setup --non-interactive --force --workers <原执行方名> --adapter <原执行方名>=dsh --bin <原执行方名>=<dsh 路径>`，三处写同一个名字；配置里只有这一个执行方时用这个）。详见 `references/setup.md`。改之前建议备份配置文件。
- OpenCode 专用状态目录 `<数据目录>/agent-state/opencode` 里有你在那里登录时存的 DeepSeek API key，agent-bridge 不再使用它，也不会替你删；不需要就自己删掉。
- **`send` 不写 `--level` 会退出码 3（`level_required`），什么都不派发**。本版只有 `--level review`。只写 `--task review` 不够。主窗口用的 skill（`SKILL.md`、`references/`）已同步，自己写的脚本要补上。`resume` 沿用 run 的级别，可以不写。
- accepted 回执新增 `level` 和 `capabilities`（一行能力说明 + 每项状态）；`doctor` 的每个执行方新增 `levels`，和派发用同一套判定。能力状态是“可用 / 关闭 / 不支持 / 未验证”。
- 能力要求用结构化参数提出：`--require <能力>`、`--network-rounds <N>`；不满足就退出码 3（`capability_unavailable`），不悄悄降级。要求记在 run 里，之后每轮续接都复核，续接去不掉。`--network-rounds` 本版一律不支持（0.6.3 开放）。
- 能力证据按验收时的**确切版本**、平台（macOS）和架构（arm64）登记：执行方更新到同一发行线的新版本（例如 Claude Code 会自动更新）后，版本门槛照常放行，但能力说明里原本“可用”“关闭”的项都会显示“未验证”，用 `--require` 提出的要求会被拒绝；0.6.2 的 `verify-worker` 复验后恢复。
- Codex 只读审核的能力说明里，“执行命令”和“网页工具”是“未验证”：Codex 的只读沙箱里命令工具仍在（写入和联网被沙箱拒绝），作为能力的验收在 0.6.2；网页搜索关闭的验证也在 0.6.2。
- 安装不再需要 OpenCode；Node.js 只有 npm 装的旧版 Codex / Claude Code 启动器才需要。

升级：做完和 0.5.0 相同的升级前检查（见下文，尤其确认没有正在运行的写入任务、没有未解除的清理记录）后 `./install.sh --mode copy --no-setup --force` → 按上面删掉配置里的 OpenCode 执行方 → `agent-bridge doctor`。

回退到 0.6.0（tag：`v0.6.0`）：先做同样的检查，重新安装 0.6.0，再恢复备份的配置文件（要用回 deepseek-oc 写入的话，还要保留 `agent-state/opencode`）。0.6.0 不认 `--level`，要去掉这个参数；0.6.1 登记的能力要求（`requirements`）0.6.0 不会执行。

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
- 已知限制见 0.5.0 版的 `references/implement.md`（0.6.1 起这个文件随写入任务一起移除，看 tag `v0.5.0`）。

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
