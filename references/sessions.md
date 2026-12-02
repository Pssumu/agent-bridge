# 会话：续接与找回

规则：同一个主窗口对话里，**同一执行方**对应一个 run（一个执行方会话）。同一对话可以同时有“Codex 审核”和“DeepSeek 审核”两个话题。新对话开新 run。找不回时先问用户，绝不自动新开。

每个 run 属于建它的主窗口（claude 或 codex），**不能跨主窗口续接**。下面命令里的 `<主窗口参数>` 见 SKILL.md 开头的表。

## 选 send 还是 resume

- 这个对话里已经有这个执行方的 run_id → `resume --run <run_id> --project <当前项目目录> <主窗口参数>`（带上 `--project`，工具会核对项目没换；级别沿用这个 run）。
- 没有 run_id，但用户说的是之前的话题、或你不确定 → 先 `find` / `list`；确定不了就问用户，不要直接 `send`。
- 确定是新话题 → `send --level review …`。工具也会检查，冲突时返回退出码 3。

续接默认沿用首轮的模型和推理强度；用户明确要换时加 `--model` / `--effort`，只对这一轮生效。

## needs_user（退出码 3）怎么处理

下表里的“新开”都是 `send --new --level review …`。

| code | 含义 | 问用户什么 |
|---|---|---|
| `binding_exists` | 当前对话已绑定 `run_id` | 接着这个话题（resume），还是新开一个（用户同意后 `send --new`） |
| `binding_unverified` | 当前对话有一条旧版本留下的绑定，确认不了它属于这个对话（`runs` 里的 run 被别的对话续接过，或记录读不了） | 列出这些 run，问用户是续接其中一个（resume），还是新开（用户同意后 `send --new`）。`find` 也会列出它们，带 `unverified`，`resumable` 为 false |
| `recent_runs` | 同项目、同执行方、同一主窗口最近有别的对话的 run（列在 `runs` 里） | 列出这些 run 的标题和时间，问接哪一个，还是新开 |
| `no_native_session` | 这个 run 没拿到执行方会话 ID，无法续接 | 是否新开 |
| `project_mismatch` | 指定的项目目录和 run 不一致 | 确认用哪个目录 |
| `host_mismatch` | 这个 run 属于另一个主窗口（`run_host`） | 告诉用户回那个主窗口续接；或者在当前窗口新开（用户同意后 `send --new`） |
| `host_unknown` | 记录不全或互相矛盾，判断不出 run 属于哪个主窗口（`evidence`） | 把证据给用户看，问回原窗口续接还是新开；不要自己改记录 |
| `level_required` | `send` 没写权限级别（`levels` 给出这个执行方每个级别的一行能力说明） | 补上 `--level review` 重新运行（本版只有这一个级别，不用问用户） |
| `level_mismatch` | 续接时写的 `--level` 和这个 run 的级别不一致 | 续接不能改级别；要换级别就问用户后新开 |
| `capability_unavailable` | `--require` / `--network-rounds` 要求的能力不可用（`problems` 写明哪项、状态、原因）；续接时也会复核这个 run 已登记的要求（首轮和之前续接时加的），版本或配置变了可能报这个 | 把原因告诉用户，由用户换执行方、或去掉这项要求。不要自己去掉要求重发。`persisted` 里的是这个 run 已登记的要求，续接去不掉：用户要去掉，只能新开（用户同意后 `send --new --level review …`，不带这项要求） |
| `cleanup_unconfirmed` | 上一次运行的执行方进程没能确认已经退出，可能还在运行（`markers` 列出 run、标记、进程组号） | 把 `markers` 告诉用户，请用户核实（如 `ps -o pid,pgid,command -g <pgid>`），确认进程都停了再运行 `agent-bridge release --run <run_id> --marker <标记>`，然后重新 resume / send。**不要自己 release**。`auto_release` 为 true 的记录，进程组没了以后下次续接会自动解除；0.6.1 之前写入任务留下的记录（`task` 为 implement）只能由用户核实后 release |

## 旧版本留下的写入 run、已移除的执行方

0.6.1 移除了写入任务和 OpenCode 执行方。之前留下的写入 run（`task` 为 implement）、OpenCode 的审核 run：

- `list` / `show` / `find` 照常能看；`find` 里它们的 `resumable` 为 false，`not_resumable.reason` 是 `task_removed` 或 `adapter_removed`，也不会挡住新话题。
- `resume` 报 `unsupported_task`（退出码 2），什么都不改。告诉用户这个话题只能查看；要继续讨论，就问用户后用现有执行方新开（`send --new --level review …`）。不要换个执行方续接。

用户选了某个 run 就 `resume --run <它> --project <确认过的项目目录> <主窗口参数>`，会自动把当前对话重新绑定到这个 run（只限同一主窗口的 run）。

## 找回

- `agent-bridge find <主窗口参数>`：当前对话绑定的所有 run（每个带 worker、task、host、`resumable`）。顶层 `run_id` 只在恰好一个可续接时给出。没有会话 ID 时它会提示改用 `list`。
- `agent-bridge list [--project <dir>]`：最近的 run，带 `host`；归属有矛盾的带 `owner_conflict`。
- 对话被压缩后，以对话里记下的 run_id 为准；也找不到就问用户。
