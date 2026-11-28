# 会话：续接与找回

规则：同一个主窗口对话里，**同一执行方 + 同一任务类型**对应一个 run（一个执行方会话）。同一对话可以同时有“Codex 审核”和“DeepSeek 写入”两个话题。新对话开新 run。找不回时先问用户，绝不自动新开。

每个 run 属于建它的主窗口（claude 或 codex），**不能跨主窗口续接**。下面命令里的 `<主窗口参数>` 见 SKILL.md 开头的表。

## 选 send 还是 resume

- 这个对话里已经有这个执行方的 run_id → `resume --run <run_id> --project <当前项目目录> <主窗口参数>`（带上 `--project`，工具会核对项目没换）。
- 没有 run_id，但用户说的是之前的话题、或你不确定 → 先 `find` / `list`；确定不了就问用户，不要直接 `send`。
- 确定是新话题 → `send`。工具也会检查，冲突时返回退出码 3。

续接默认沿用首轮的模型和推理强度；用户明确要换时加 `--model` / `--effort`，只对这一轮生效。

## needs_user（退出码 3）怎么处理

| code | 含义 | 问用户什么 |
|---|---|---|
| `binding_exists` | 当前对话已绑定 `run_id` | 接着这个话题（resume），还是新开一个（用户同意后 `send --new`） |
| `binding_unverified` | 当前对话有一条旧版本留下的绑定，确认不了它属于这个对话（`runs` 里的 run 被别的对话续接过，或记录读不了） | 列出这些 run，问用户是续接其中一个（resume），还是新开（用户同意后 `send --new`）。`find` 也会列出它们，带 `unverified`，`resumable` 为 false |
| `recent_runs` | 同项目、同执行方、同一主窗口最近有别的对话的 run（列在 `runs` 里） | 列出这些 run 的标题和时间，问接哪一个，还是新开 |
| `no_native_session` | 这个 run 没拿到执行方会话 ID，无法续接 | 是否新开 |
| `project_mismatch` | 指定的项目目录和 run 不一致 | 确认用哪个目录 |
| `host_mismatch` | 这个 run 属于另一个主窗口（`run_host`） | 告诉用户回那个主窗口续接；或者在当前窗口新开（用户同意后 `send --new`） |
| `host_unknown` | 记录不全或互相矛盾，判断不出 run 属于哪个主窗口（`evidence`） | 把证据给用户看，问回原窗口续接还是新开；不要自己改记录 |
| `write_scope_changed` | 写入 run 登记的可写目录（或执行方的专用状态目录）被改名、移动、替换，或不再允许写入 | 告诉用户原因；要继续就在用户确认的目录上新开（用户同意后 `send --new`）。不要换个目录续接 |
| `session_state_unavailable` | 写入 run 的执行方会话不在专用状态目录里（0.4.0 或别的状态目录建的），续接找不到它 | 是否新开（用户同意后 `send --new`） |
| `implement_state_unverified` | 数据目录里有读不了或损坏的 run 记录（`unreadable`），确认不了有没有还没停下的写入任务 | 把这些记录告诉用户，由用户检查或移走；不要自己删 |
| `cleanup_unconfirmed` | 上一次运行的执行方进程没能确认已经退出，可能还在运行（`markers` 列出 run、标记、进程组号）。写入任务时，同一数据目录下任何写入 run 有这种记录都会报 | 把 `markers` 告诉用户，请用户核实（如 `ps -o pid,pgid,command -g <pgid>`），确认进程都停了再运行 `agent-bridge release --run <run_id> --marker <标记>`，然后重新 resume / send。**不要自己 release**。`auto_release` 为 true 的记录，进程组没了以后下次续接会自动解除 |

用户选了某个 run 就 `resume --run <它> --project <确认过的项目目录> <主窗口参数>`，会自动把当前对话重新绑定到这个 run（只限同一主窗口的 run）。

## 找回

- `agent-bridge find <主窗口参数>`：当前对话绑定的所有 run（每个带 worker、task、host、`resumable`）。顶层 `run_id` 只在恰好一个可续接时给出。没有会话 ID 时它会提示改用 `list`。
- `agent-bridge list [--project <dir>]`：最近的 run，带 `host`；归属有矛盾的带 `owner_conflict`。
- 对话被压缩后，以对话里记下的 run_id 为准；也找不到就问用户。
