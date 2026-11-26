# agent-bridge

在一个 agent（**主窗口**）里聊天时，把任务交给本机另一个 agent（**执行方**），并在同一对话里拿回结构化结果。目前支持：主窗口 Claude Code → 执行方 Codex，或 DeepSeek（经 OpenCode）。任务类型：只读审核（`review`，两者都支持），受限写入（`implement`，只有 DeepSeek，只能写指定目录）。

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

开发时用 `--mode link`，skill 目录直接链接到本仓库，改代码立即生效。

## 首次设置

`agent-bridge setup` 一次问完，写进 `~/.config/agent-bridge/config.json`（可用环境变量 `AGENT_BRIDGE_CONFIG` 改位置），以后不再询问：

| 项目 | 默认 |
|---|---|
| 数据目录（全部通信记录） | **必问**；回车采用 `~/.agent-bridge`（Finder 中隐藏），可改为如 `~/Documents/agent-bridge-data` |
| 主窗口 agent | claude |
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

单次换模型：`--model gpt-6.2-sol --effort xhigh`。指定执行方：`--worker deepseek`（默认用配置里的 `default_worker`）。

| 执行方 | adapter | 只读怎么保证 | 回复格式 |
|---|---|---|---|
| codex | codex | Codex 系统级只读沙箱（`-s read-only`） | Codex 按 schema 强制输出 |
| deepseek | opencode | 临时只读 agent：默认全部拒绝，只放开 read/grep/glob/list；不是系统沙箱 | 格式要求写进请求，桥接层校验，不合格记为失败 |

## 规则

- 只在你明确要求时派发。
- 只读：执行方可以读整台电脑上你有权限读的文件，但不能写。
- 同一对话里，同一执行方 + 同一任务类型续接同一个执行方会话；找不回时先问你，不会自动新开。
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

使用假的 Codex（`tests/fake_codex.py`），不消耗额度。

## 卸载

删除 skill 目录、各宿主 skills 目录里的软链接、`~/.local/bin/agent-bridge`，需要的话再删配置文件和数据目录。

## 扩展

新增执行方、主窗口、跨设备等见 [docs/extending.md](docs/extending.md)。

## 致谢

核心功能参考 [Orca](https://github.com/stablyai/orca)（Copyright (c) 2026 Lovecast Inc.，MIT 许可证）的 agent 间通信与协作设计：信箱存储消息、派任务时注入开场白、任务结束时叫醒协调方、执行方交差。agent-bridge 是按这一设计独立实现的，没有复制 Orca 的代码。

## 许可证

[MIT](LICENSE) © 2026 Pssumu
