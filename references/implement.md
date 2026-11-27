# 写入任务（implement）

只有用户明确要执行方写文件时才用。支持的执行方：`deepseek`（dsh）、`deepseek-oc`（OpenCode）、`claude`（Claude Code，主窗口不是 Claude 时）；Codex 会返回 `unsupported_task`。

```
agent-bridge send --worker deepseek --task implement --project <可写目录的绝对路径> \
  --request-file <请求文件> --host-session <会话ID>
```

## 边界：deepseek（dsh）

- workspace-write 预设，macOS 上由 Seatbelt 系统沙箱执行：只能写 `--project` 目录，**以及系统临时目录**（`/tmp`、`/private/tmp` 等，官方设计如此）。
- 能读整台电脑（读不受限制），素材可以放在目录外。
- 没有执行命令、联网、子 agent 工具（每轮用 patch 关掉），不需要批准的升级一律拒绝。
- 已实测（dsh 0.2.2-rc.5）：目录内写入成功；写 home 下的目录外文件被沙箱拒绝；改 `/private/tmp` 下的文件成功（临时目录可写）。所以 `--project` 不要放在临时目录里，也不要把重要文件放在临时目录。

## 边界：claude（Claude Code 工具权限，不是系统沙箱）

- 和只读审核同一组隔离参数（`--safe-mode`、`--setting-sources ""`、`--strict-mcp-config`、`--permission-mode dontAsk`），多放开 `Edit`、`Write` 两个工具，预先批准只限项目目录（`Edit(./**)`、`Write(./**)`，`./` 是 `--project`）；dontAsk 模式下其余写入一律拒绝。
- 没有执行命令（没有 Bash）、联网、子 agent 工具。能读整台电脑（读不受限制），素材可以放在目录外。
- 已实测（claude 2.1.316，2026-11-27）：项目内新建、修改成功；绝对路径写项目外、`../` 写项目外、经项目里指向项目外的软链接写入都被拒绝（按软链接解析后的真实路径判断）；没有 Bash。只在已验证的版本范围（2.1.x，≥ 2.1.316）启用。
- 主窗口是 Claude Code 时不能派给 claude（`self_dispatch`）。

## 边界：deepseek-oc（OpenCode 工具权限，不是系统沙箱）

- 只能在 `--project` 目录里读写；目录外的文件不能读也不能写（`external_directory: deny`）。
- 不能执行命令（`bash: deny`），不能联网、不能派子任务。
- 不能把主目录或根目录作为可写目录。
- 已实测：目录内写入成功；写上一级目录、读目录外文件被拒绝；没有 bash。没测过的操作不要对用户打包票。

## 请求怎么写

- 列明**允许改动的文件**，以及要先读的素材（deepseek-oc 读不到目录外，素材要放进可写目录里；deepseek 没有这个限制）。
- 写清验收条件：做完长什么样。

## 结果怎么核对

- final 回执的 `result`：done / partial / blocked；`changes`：桥接层在这一轮前后对可写目录做快照比较得到的**净变化**（新增 / 修改 / 删除），跳过 `.git`、`node_modules` 等目录。
- 以 `changes` 为准，不以执行方自述为准；两者不一致时 `reply.md` 会提示。
- 快照只能看到目录内的变化（dsh 写到临时目录的东西看不到），也分不清同一时间窗口里别人做的改动：执行方运行期间，主窗口不要改这个目录。
- 失败或中断时同样会记录 `changes`；中断时也请直接看目录差异（如 `git diff`）。
- 确认不了执行方已经停止时，`changes` 是 `{"final": false, "note": ...}`，没有三个列表：改动可能还在发生，不能当成“没改”。这时也会留下清理记录（见 `sessions.md` 的 `cleanup_unconfirmed`）。
- 同一个数据目录下，同一可写目录同时只能有一个写入任务（目录锁）；另一个正在跑时报 `busy`。这个目录上有没停干净的写入进程时，新的写入任务报 `cleanup_unconfirmed`，只读审核照常派发但会提醒文件可能还在变。
- 向用户汇报前先审 diff，不自动合并或提交。
