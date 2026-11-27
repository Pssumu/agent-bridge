# 设计

## 对应 Orca

核心功能参考 [Orca](https://github.com/stablyai/orca)（MIT）的 agent 协作机制，独立实现，未复制其代码。

| Orca | agent-bridge |
|---|---|
| SQLite 信箱 | 文件信箱 `<数据目录>/runs/`，信件用 agent-hub 格式 |
| 往 worker 终端打字派任务 | adapter 启动执行方 CLI，请求经 stdin |
| hook 判断空闲后打字叫醒 | 主窗口后台运行命令，进程退出时宿主叫醒主窗口 |
| `worker_done` | 退出码 0 + 完成事件 + 回复通过 schema 校验 |
| `ask` / `reply` | 续接同一执行方会话 |

## 分层

```
SKILL.md / references/     给 agent：何时用、怎么用（SKILL.md 精简，其余按需）
scripts/agent_bridge/
  cli.py                   参数解析、退出码
  core.py                  send / resume / clean 流程和不变量
  config.py                配置定位、数据目录优先级
  mailbox.py               run 目录、meta、信件
  sessions.py              主窗口会话 ↔ run 绑定（全局锁）
  hosts.py                 主窗口解析、run 归属判定、子进程环境清理
  convert.py               附件检查与转换
  validate.py              回复 schema 校验
  receipt.py               回执与回复渲染
  setup.py                 首次部署
  adapters/                每个执行方一个文件
```

## 不变量

1. `send` 是新话题入口：当前会话已绑定，或同项目同执行方最近有别的对话的 run → 返回 `needs_user`，不派发；用户确认后才加 `--new`。
2. 每轮都显式传只读沙箱和项目目录，不依赖续接继承。
3. 一轮完成 = 退出码 0 + 完成事件 + 回复通过 schema。否则记录证据，不重试。
4. 一看到执行方会话 ID 就原子写入；续接时 ID 不一致即失败。
5. `sessions.json` 读改写持有全局锁；每轮持有 run 锁，同一 run 不并发。
6. 清理只删 `inputs/`，记录和回执保留。
7. 运行时只读配置，不重新探测。
8. 主窗口只认显式 `--host` > `AGENT_BRIDGE_HOST` > 默认 claude，不按环境变量推断。
9. run 归属由 `hosts.run_owner` 统一判定（meta.host、host_session 前缀、绑定键前缀）；`resume` 在写绑定和轮次之前判定，跨主窗口返回 `host_mismatch`，判定不了返回 `host_unknown`，都不改任何记录。
10. 执行方不能是主窗口自己（按 adapter 比较）。
11. 启动执行方前移除明确列出的宿主标记（`hosts.HOST_MARKERS`），认证、策略、沙箱提示变量保留。

## 退出码

0 完成 · 1 执行失败 · 2 参数或环境问题（未派发）· 3 需要用户决定（未派发）

## 已知限制

- 只支持 macOS / Linux（`fcntl` 文件锁）。
- 只读沙箱只限制写，不限制读。
- OpenCode（deepseek-oc）没有系统级沙箱：只读靠 OpenCode 的工具权限（默认拒绝 + 只放开读取类工具）。
- dsh（deepseek）的写入任务允许写系统临时目录（官方 workspace-write 设计）；桥接层的改动核对只看 `--project` 目录。dsh 不强制 JSON schema。
- OpenCode 不强制 JSON schema：模型偶尔输出不合法 JSON，会被记为 bad_json。
- Claude 执行方的只读靠 CLI 参数（`--safe-mode`、`--tools` 等），不是系统沙箱；企业托管策略不受控制，服务器下发的策略本地检测不到。只在已验证的 CLI 版本上启用。
- 回退到 0.2.0 时只恢复桥接层状态（数据目录快照、配置）；执行方自己保存的会话历史不回退。
- pdf 不转换。
- `${CLAUDE_SESSION_ID}` 不稳定或不可用时，靠对话里记下的 run_id 和 `recent_runs` 检查兜底。
