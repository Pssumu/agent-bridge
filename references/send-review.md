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

## 参数

| 参数 | 说明 |
|---|---|
| `--project <dir>` | 执行方的工作目录。只读任务也能读目录外的文件 |
| `--attach <file>` | 可重复。docx 会转 Markdown，见 `attachments.md` |
| `--model` / `--effort` | 只对这一轮生效；send 不写就用配置里的默认值，resume 不写就沿用这个 run 首轮的设置 |
| `--worker <name>` | 不写就用这个主窗口的默认执行方（`default_worker_by_host`），再退到全局 `default_worker`；例如 `codex`、`claude`、`deepseek` |
| `--host` / `--host-session` | 主窗口和它的会话 ID，见 SKILL.md 开头的表 |
| `--task` | `review`（默认，只读审核）或 `implement`（只能写 `--project` 目录，见 `implement.md`） |
| `--title` | 话题名（默认取请求第一行） |
| `--timeout-minutes` | 只对这次生效，默认见配置（初始 20） |

模型名写错时执行方会报错，把报错原样告诉用户，不要换成别的模型。

## 回执

stdout 每行一个 JSON：

1. `{"event":"accepted","run_id":...,"round":N,...}`：已接收。
2. `{"event":"final","status":"completed","verdict":...,"summary":...,"reply_md":...}`：完成；其他 `status`（failed / timeout）见 `errors.md`。

退出码：0 完成 · 1 执行失败（已记录，未重试）· 2 参数或环境问题（未派发）· 3 需要用户决定（未派发）。

## 汇报给用户

`agent-bridge show --run <run_id>` 读完整回复，然后说明：结论、每条意见你认同与否和理由、打算怎么改、执行方提出的 questions。不要直接照着改，先等用户确认。
