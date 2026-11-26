# 写入任务（implement）

只有用户明确要执行方写文件时才用。目前只有 OpenCode 执行方（如 `deepseek`）支持；Codex 会返回 `unsupported_task`。

```
agent-bridge send --worker deepseek --task implement --project <可写目录的绝对路径> \
  --request-file <请求文件> --host-session <会话ID>
```

## 边界（由 OpenCode 工具权限执行，不是系统沙箱）

- 只能在 `--project` 目录里读写；目录外的文件不能读也不能写（`external_directory: deny`）。
- 不能执行命令（`bash: deny`），不能联网、不能派子任务。
- 不能把主目录或根目录作为可写目录。
- 已实测：目录内写入成功；写上一级目录、读目录外文件被拒绝；没有 bash。没测过的操作不要对用户打包票。

## 请求怎么写

- 列明**允许改动的文件**，以及要先读的素材（素材要放进可写目录里，它读不到目录外）。
- 写清验收条件：做完长什么样。

## 结果怎么核对

- final 回执的 `result`：done / partial / blocked；`changes`：桥接层在这一轮前后对可写目录做快照比较得到的**净变化**（新增 / 修改 / 删除），跳过 `.git`、`node_modules` 等目录。
- 以 `changes` 为准，不以执行方自述为准；两者不一致时 `reply.md` 会提示。
- 快照只能看到目录内的变化，也分不清同一时间窗口里别人做的改动：执行方运行期间，主窗口不要改这个目录。
- 失败或中断时同样会记录 `changes`；中断时也请直接看目录差异（如 `git diff`）。
- 向用户汇报前先审 diff，不自动合并或提交。
