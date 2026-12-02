# 写请求、派发、看回执

## 请求怎么写

执行方没有你的对话记忆，请求要能单独看懂：

```markdown
# <一句话说明要审什么>

## 背景
<项目是什么、做到哪一步、用户已经定下的决定>

## 请审核
<计划正文，或指向附件/项目里的文件>

## 重点看
1. <具体问题>
2. ...
```

- 第一行标题会成为话题名。
- 要读的文件：放进 `--attach`（会转成副本），或写明项目里的路径。
- 续接（resume）时只写这一轮的新内容：改了什么、回答它上轮的 questions、希望复查哪里。

## 让执行方参考某个 skill

执行方默认不会用上你的 skill，这是隔离的一部分，各执行方的做法不同：
- Claude 用 `--safe-mode`；
- DeepSeek（dsh）用 patch 关掉 skills；
- Codex 不列出 skill 清单（`skills.include_instructions=false`，实测模型看到的输入里没有 skill 清单），同时请求关闭内置 skill（`skills.bundled.enabled=false`）。

需要它按某个 skill 的做法来时，把那个 skill 的 `SKILL.md` 当普通参考文件交给它：

- 用 `--attach <skill 目录>/SKILL.md` 附上（会转成副本），或在请求里写明它的完整路径；
- 在请求的“背景”或“重点看”里写一句：“请先读附件里的 SKILL.md，按里面的流程和标准完成本次任务”；
- skill 还引用了别的文件（`references/…`）时，把用得上的一起附上或写明路径。

局限：
- skill 附带的脚本能不能跑看执行方：Claude、DeepSeek（dsh）的只读审核没有命令工具，只能参考写法；Codex 的只读审核能执行命令，但在只读沙箱里，写文件和联网会被拒绝，只有只读的脚本能跑；
- skill 里依赖 hooks、MCP、插件的部分不会生效；
- 执行方只是“读后照做”，不会像原生 skill 那样被自动触发，每次需要时都要附上。

某类任务（例如审核）总要用同一个 skill 时，可以每次派发都默认附上它的 `SKILL.md`。

## 权限级别和能力

- 本版只有**只读审核**一档（`--level review`）：执行方能读项目内外的文件，不能写。写入任务在 0.6.1 移除，以后 dsh 写入验收通过后再加写入档。
- 每项能力的状态是 **可用 / 关闭 / 不支持 / 未验证** 之一（`available` / `closed` / `unsupported` / `unverified`），按执行方 × 级别 × 平台 × 版本 × 本轮配置判定，不靠执行方自报。执行方版本不是验收时的那个版本（哪怕是同一发行线的小版本，例如 Claude Code 自动更新后），或平台 / 架构不同、沙箱预检没通过时，原本“可用”“关闭”的项都记为“未验证”；普通派发照常，只是用 `--require` 提出的要求会被拒绝。
- 模型 API 不算“联网”；客户端自己的后台出站（认证、遥测）单独说明（`notes.client_outbound`）。
- 只读审核不是“保密”模式：执行方能读整台电脑上你有权限读的文件。它在项目里做的事会留下执行方自己的会话记录和日志（在它自己的状态目录里），桥接层另在数据目录里保存每轮的请求、回复和输出。

## 参数

| 参数 | 说明 |
|---|---|
| `--project <dir>` | 执行方的工作目录。只读任务也能读目录外的文件 |
| `--attach <file>` | 可重复。docx 会转 Markdown，见 `attachments.md` |
| `--model` / `--effort` | 只对这一轮生效；send 不写就用配置里的默认值，resume 不写就沿用这个 run 首轮的设置 |
| `--worker <name>` | 不写就用这个主窗口的默认执行方（`default_worker_by_host`），再退到全局 `default_worker`；例如 `codex`、`claude`、`deepseek` |
| `--host` / `--host-session` | 主窗口和它的会话 ID，见 SKILL.md 开头的表 |
| `--level` | **send 必填**，本版只有 `review`（只读审核）。不写报 `level_required`（退出码 3）。resume 沿用这个 run 的级别，可以不写 |
| `--task` | 旧参数，可以不写；只接受 `review`。只写 `--task` 不够 |
| `--require <能力>` | 可重复。要求执行方具备某项能力（`read_project`、`read_outside`、`write`、`exec`、`exec_network`、`web_tools`、`mcp`、`native_skills`）；不是“可用”就报 `capability_unavailable`（退出码 3），不悄悄降级。要求记在 run 里（续接时可以再加，不能去掉），之后每轮续接都复核；要去掉只能新开 |
| `--network-rounds <N>` | 按轮联网。本版不支持，一律报 `capability_unavailable`（0.6.3 开放） |
| `--title` | 话题名（默认取请求第一行） |
| `--timeout-minutes` | 只对这次生效，默认见配置（初始 20） |

模型名写错时执行方会报错，把报错原样告诉用户，不要换成别的模型。

## 回执

stdout 每行一个 JSON：

1. `{"event":"accepted","run_id":...,"round":N,"level":...,"capabilities":{"line":...,"states":{...}},...}`：已接收。`capabilities.line` 是本轮实际生效的能力，一行，可以原样转告用户，例如 `codex · 只读审核 · 可用：读项目内、读项目外 · 未验证：执行命令、网页工具 · 关闭：写入、命令联网、MCP、原生 skill`；每项的原因记在这一轮的记录里（`show --json`）。`agent-bridge doctor` 的 `workers.<名字>.levels` 用的是同一套判定。
2. `{"event":"final","status":"completed","verdict":...,"summary":...,"reply_md":...}`：完成；其他 `status`（failed / timeout）见 `errors.md`。

退出码：0 完成 · 1 执行失败（已记录，未重试）· 2 参数或环境问题（未派发）· 3 需要用户决定（未派发）。

## 汇报给用户

`agent-bridge show --run <run_id>` 读完整回复，然后说明：结论、每条意见你认同与否和理由、打算怎么改、执行方提出的 questions。不要直接照着改，先等用户确认。
