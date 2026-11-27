# agent-bridge

在一个 agent（**主窗口**）里聊天时，把任务交给本机另一个 agent（**执行方**），并在同一对话里拿回结构化结果。

- 主窗口：Claude Code、Codex，可以同时启用。在 Claude 里聊天就派 Codex / DeepSeek，在 Codex 里聊天就派 Claude Code / DeepSeek，两边共用同一份 skill、配置和数据目录，记录互不干扰。
- 执行方：Codex、Claude Code、DeepSeek（默认走 DeepSeek 官方 harness `dsh`，也可经 OpenCode）。不会派给自己。
- 任务类型：只读审核（`review`，都支持），受限写入（`implement`，DeepSeek 和 Claude Code 支持，只能写指定目录；Codex 不支持）。

核心功能参考 [Orca](https://github.com/stablyai/orca)（MIT 许可证）的 agent 协作机制：“信箱 → 开场白 → 叫醒 → 交差”，对应关系见 [docs/design.md](docs/design.md)。

## 安装

必需：git、Python 3.9+，仅支持 macOS / Linux。选装：各类 agent（Claude Code、Codex CLI、接 DeepSeek 的 [OpenCode](https://opencode.ai)），按需要装；docx 附件需要 [pandoc](https://pandoc.org)。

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
| claude | claude | `--safe-mode` 等参数关闭 hooks / MCP / CLAUDE.md，只给 Read/Grep/Glob，`dontAsk` 拒绝其余；写入任务另给 Edit/Write，只批准项目目录；不是系统沙箱，见 `references/hosts.md` | `--json-schema` 强制输出 |

## 规则

- 只在你明确要求时派发。
- 只读：执行方可以读整台电脑上你有权限读的文件，但不能写。
- 同一对话里，同一执行方 + 同一任务类型续接同一个执行方会话；找不回时先问你，不会自动新开。
- 每个话题属于发起它的主窗口，不能从另一个主窗口续接。
- 写入任务（`--task implement`）只能写 `--project` 目录，改了什么由 agent-bridge 实测核对。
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
```

清理附件副本：`agent-bridge clean [--older-than 30d] [--run <id>] [--dry-run]`。只删 `inputs/`，记录和回执保留。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

使用假的 Codex / OpenCode / Claude（`tests/fake_*.py`），不消耗额度。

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
