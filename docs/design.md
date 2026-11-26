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

## 退出码

0 完成 · 1 执行失败 · 2 参数或环境问题（未派发）· 3 需要用户决定（未派发）

## 已知限制

- 只支持 macOS / Linux（`fcntl` 文件锁）。
- 只读沙箱只限制写，不限制读。
- OpenCode（DeepSeek）没有系统级沙箱：只读靠 OpenCode 的工具权限（默认拒绝 + 只放开读取类工具）。
- OpenCode 不强制 JSON schema：模型偶尔输出不合法 JSON，会被记为 bad_json。
- pdf 不转换。
- `${CLAUDE_SESSION_ID}` 不稳定或不可用时，靠对话里记下的 run_id 和 `recent_runs` 检查兜底。
