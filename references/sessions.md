# 会话：续接与找回

规则：同一个主窗口对话里，**同一执行方 + 同一任务类型**对应一个 run（一个执行方会话）。同一对话可以同时有“Codex 审核”和“DeepSeek 写入”两个话题。新对话开新 run。找不回时先问用户，绝不自动新开。

## 选 send 还是 resume

- 这个对话里已经有这个执行方的 run_id → `resume --run <run_id> --project <当前项目目录>`（带上 `--project`，工具会核对项目没换）。
- 没有 run_id，但用户说的是之前的话题、或你不确定 → 先 `find` / `list`；确定不了就问用户，不要直接 `send`。
- 确定是新话题 → `send`。工具也会检查，冲突时返回退出码 3。

续接默认沿用首轮的模型和推理强度；用户明确要换时加 `--model` / `--effort`，只对这一轮生效。

## needs_user（退出码 3）怎么处理

| code | 含义 | 问用户什么 |
|---|---|---|
| `binding_exists` | 当前对话已绑定 `run_id` | 接着这个话题（resume），还是新开一个（用户同意后 `send --new`） |
| `recent_runs` | 同项目同执行方最近有别的对话的 run（列在 `runs` 里） | 列出这些 run 的标题和时间，问接哪一个，还是新开 |
| `no_native_session` | 这个 run 没拿到执行方会话 ID，无法续接 | 是否新开 |
| `project_mismatch` | 指定的项目目录和 run 不一致 | 确认用哪个目录 |

用户选了某个 run 就 `resume --run <它> --project <确认过的项目目录> --host-session <当前会话ID>`，会自动把当前对话重新绑定到这个 run。

## 找回

- `agent-bridge find --host-session <会话ID>`：当前对话绑定的所有 run（每个带 worker 和 task）。
- `agent-bridge list [--project <dir>]`：最近的 run。
- 对话被压缩后，以对话里记下的 run_id 为准；也找不到就问用户。
