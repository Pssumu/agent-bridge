# 写入任务（implement）

只有用户明确要执行方写文件时才用。

## 先确认可写目录（铁律）

- `--project` 只能是**用户在对话里明确批准写入的那个目录**。不要自己挑目录、不要用上级目录图方便，也不要把用户只是提到的目录当成批准。
- 只能给一个 `--project`；不能是根目录、主目录、它们的上级、数据目录（`project_not_allowed`），也不能在 git 元数据（`.git` 里面、裸仓库、gitdir）里面（`write_guard_unavailable`）。
- 续接时必须是同一个目录（同一个真实目录，按目录身份核对）；目录被改名、移动或替换会报 `write_scope_changed`，要问用户。

## 0.5.0 里谁能写

| 执行方 | 写入任务 | 说明 |
|---|---|---|
| `deepseek-oc`（OpenCode） | **可用** | 桥接层 Seatbelt 系统沙箱 + 出站代理；只验收了 opencode 1.19.6（arm64，macOS），模型必须是 `deepseek/…` |
| `codex` | 暂停 | 它自带的沙箱只保护顶层 `.git`，又能执行命令；报 `write_guard_unavailable` |
| `claude` | 0.5.1 再开放 | 报 `write_guard_unavailable` |
| `deepseek`（dsh） | 以后的版本 | 报 `write_guard_unavailable` |

只读审核不受影响，所有执行方照常可用。Linux 上没有 Seatbelt，写入任务一律 `write_guard_unavailable`；不支持 Windows。

```
agent-bridge send --worker deepseek-oc --task implement --project <用户批准的目录> \
  --request-file <请求文件> <主窗口参数>
```

## 第一次用：登录专用状态目录

opencode 的写入任务不用你平时的 opencode 数据，而是在 `<数据目录>/agent-state/opencode` 里运行（会话、日志、登录都在这里）。第一次会报 `opencode_login_required`，回执里的 `command` 是登录命令：**让用户本人在终端运行并粘贴 DeepSeek API key**，你不要代填、也不要去别处复制密钥。`agent-bridge doctor` 的 `write_state` 显示这个目录和是否已登录。

## 边界：deepseek-oc（系统级，经过真实验收）

- **读**：不限，素材可以放在目录外。
- **写**：只有 `--project`、本轮私有临时目录（执行方的 `TMPDIR`），以及 opencode 自己的状态目录（数据库、日志）。`/tmp`、目录外的绝对路径、`../`、指向外面的软链接都被内核拒绝。
- **git 元数据不能写**：所有层级的 `.git`（不分大小写，含新建的）、`.git` 文件指向的 gitdir / commondir、每个仓库实际生效的 hooks 目录（如 `.husky/`）、git 配置和它 include 的文件、项目里的裸仓库。原因：git 会在用户下次执行 git 命令时、在沙箱外运行这些位置里的程序。
- **不能执行命令**（没有 bash），不能派子任务。
- **网络**：只能连桥接层的出站代理，代理只放行 `api.deepseek.com:443`（核对 TLS 里的域名）。直连时只连公网地址；你本机配了 http 代理（环境变量或系统代理，如 Clash）时，桥接层在沙箱外把这个主机名交给你的代理，最终解析和连哪个地址由你的代理决定。
- 关掉了项目配置、Claude Code 配置、外部 skills、插件、MCP、自动更新和模型目录下载；系统里有 opencode 托管配置时拒绝派发。
- 实测（opencode 1.19.6，2026-11-28）：项目内改 / 建成功；读项目外成功；上面列的越界写入、子目录 `.git`、`.husky`、独立 gitdir 都被拒；项目配置里的 MCP 没有被启动；续接是同一个会话。

## 派发前会被拦下的情况（都在 accepted 之前，执行方不会启动）

执行方在这个版本不开放写入时，建 run 之前就拒绝。下面这些要等建好 run、准备专用状态和预检时才知道，会留下一条 `not_dispatched` 的 run（只供排查，不影响下次派发）：

- 写入保护装不上或预检不通过（`write_guard_unavailable`）：沙箱、代理、git 保护任何一项确认不了就不派发，**绝不退回无保护运行**。常见原因：
  - 可写目录里有和目录外文件共用 inode 的**硬链接**（经它写会改到外面那份），或有硬链接连着 git 元数据。回执列出文件，告诉用户，由用户处理（例如复制一份替换掉）后再试。
  - 目录太大（超过 30 万个文件）或有读不了的子目录，扫描不完整。
  - `.git` 文件解析不了、git 查询失败、hooks 目录是项目根本身、要保护的路径里有控制字符。
- 主窗口命令本身在系统沙箱里，套不上 Seatbelt（`sandbox_unavailable`）。
- 专用状态目录还没登录（`opencode_login_required`）。
- 同一个数据目录下已经有写入任务在跑（`busy`，写入任务全局串行）。
- 有没停干净的写入任务、或读不了的 run 记录（`cleanup_unconfirmed` / `implement_state_unverified`）。

## 请求怎么写

- 列明**允许改动的文件**，以及要先读的素材（读不限，素材可以在目录外）。
- 写清验收条件：做完长什么样。
- 不要让它执行命令、跑测试或改 git 配置——做不到，会浪费轮次。

## 结果怎么核对

- final 回执的 `result`：done / partial / blocked；`changes`：桥接层在这一轮前后对可写目录做快照比较得到的**净变化**（新增 / 修改 / 删除），跳过 `.git`、`node_modules` 等目录。
- 以 `changes` 为准，不以执行方自述为准；两者不一致时 `reply.md` 会提示。
- `git_metadata`：执行方停下后，桥接层比对受保护的 git 元数据。warnings 里有 `git_metadata_changed` 或 `git_metadata_unverified` 时，**先别在这个项目里执行 git 命令**，告诉用户去直接查看文件。
- 回执里的 `write_scope`、`write_guard` 记录了这一轮的可写目录和保护方式。
- 快照分不清同一时间窗口里别人做的改动：执行方运行期间，主窗口和用户都不要改这个目录（桥接层也防不了运行期间沙箱外对目录的并发修改）。
- 失败或中断时同样会记录 `changes`；确认不了执行方已经停止时，`changes` 是 `{"final": false, "note": ...}`，不能当成“没改”，并会留下清理记录（见 `sessions.md` 的 `cleanup_unconfirmed`）。
- 向用户汇报前先审 diff，不自动合并或提交。

## 已知限制（要如实告诉用户）

- 执行方运行期间，沙箱外对项目目录的并发修改（用户、别的程序）不受控，也会混进 `changes`。
- 项目超过 30 万个文件拒绝派发；指向外面的硬链接要用户自己处理。
- 运行期间新建的、名字不叫 `.git` 的裸仓库，静态规则拦不住，只能靠事后比对发现。项目里已有的 hook、fsmonitor、`.gitattributes` filter 调用的项目内脚本按普通项目代码对待：执行方改了它们，`changes` 里能看到，用户要审。
- 出站代理只核对域名：同一服务（api.deepseek.com）上的其他用途区分不了；用 ECH 的连接直接拒绝。npm 等工具自己的代理设置不受管（执行方本来也不能执行命令）。
- git 元数据的事后比对里，`objects/` 下的文件和超过 8 MiB 的文件只比元数据（类型、权限、大小、inode、修改时间），不比内容；回执的 `metadata_only` 是这类文件的个数。
- 只验收了 opencode 1.19.6 / arm64；其他版本写入任务一律拒绝，`allow_unverified_version` 管不到。
