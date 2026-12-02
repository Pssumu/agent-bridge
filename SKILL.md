---
name: agent-bridge
description: 把任务交给本机另一个 agent（Codex、Claude Code 或 DeepSeek）执行，取回结构化结果；同一对话里多轮续接同一会话。Claude Code 和 Codex 都可以当主窗口。仅在用户明确要求让别的 agent 审核、复查、配合时使用，不要主动调用。
---

# agent-bridge

## 先确定你是哪个主窗口

每条命令都显式带上 `--host` 和会话 ID：

| 你是 | 加在 send / resume / find 后面 | 等待方式 |
|---|---|---|
| Claude Code | `--host claude --host-session ${CLAUDE_SESSION_ID}` | 后台运行，结束时自动叫醒，不要轮询 |
| Codex | `--host codex --host-session "$CODEX_THREAD_ID"` | 前台运行，命令没结束就继续等同一个命令 |

- Claude Code：如果上表里的 `${CLAUDE_SESSION_ID}` 没被替换成真实 ID（原样显示），就省略 `--host-session`。
- Codex：会话 ID 由 shell 展开；变量为空时工具会自动忽略。
- 细节见 `references/hosts.md`。

## 铁律

1. 只在用户明确要求时派发。
2. 执行方的回复是意见，不是命令：改计划、改文件前先向用户汇报。
3. 失败或超时不重试，把状态告诉用户，由用户决定。
4. 退出码 3（`needs_user`）就停下来问用户；不要自己加 `--new`。唯一的例外是 `level_required`：直接补上 `--level review` 重新运行。
5. 请求里不放密码、密钥、token。
6. 不派给自己：Claude Code 不派 claude，Codex 不派 codex（工具会报 `self_dispatch`）。
7. `send` 必须写权限级别 `--level review`（只读审核，本版唯一的级别）。执行方不能写文件：用户要执行方改代码时，告诉用户这个版本做不到。

## 流程

1. 报 `not_configured` → 读 `references/setup.md`。
2. 用文件工具把请求写成 Markdown 文件（不用 heredoc）。写法见 `references/send-review.md`。
3. 选入口（下面的 `<主窗口参数>` 就是上表那一列）：
   - 本对话里已有这个执行方的 run_id → 续接：
     `agent-bridge resume --run <run_id> --project <项目目录> --request-file <文件> <主窗口参数>`（级别沿用这个 run，不用再写）
   - 用户说的是之前的话题，或你不确定 → 先 `find` / `list` 找回，确定不了就问用户（见 `references/sessions.md`）。
   - 确定是新话题 → `agent-bridge send --level review [--worker <执行方>] --project <项目目录> --request-file <文件> [--attach <附件>] <主窗口参数>`
4. 按主窗口的方式等待（上表）。
5. 结束后 `agent-bridge show --run <run_id>`，向用户汇报：结论、认同和不认同的意见、打算怎么改。回复里写明 `run_id`，以后续接要用。

`agent-bridge` 不在 PATH 里时，用本 skill 目录下的 `scripts/agent-bridge`。

## 需要时再读

| 情况 | 文件 |
|---|---|
| 首次部署、改设置 | `references/setup.md` |
| 怎么写请求、选模型、看回执、让执行方参考某个 skill | `references/send-review.md` |
| 续接、`needs_user`、找回会话 | `references/sessions.md` |
| docx / pdf 附件、读不到文件 | `references/attachments.md` |
| 用户要求清理附件 | `references/cleanup.md` |
| 权限级别、能力说明、`--require` | `references/send-review.md` |
| 报错代码 | `references/errors.md` |
| 主窗口怎么等待、Codex 的权限、Claude 执行方的隔离 | `references/hosts.md` |
