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
  setup.py                 首次部署（执行方名单、别名、模型探测都从注册表读）
  identity.py              agent 身份：“不派给自己”、续接时执行方有没有换
  adapters/
    spec.py                注册信息（AdapterSpec）和导入时校验（build_registry）
    runner.py              公共进程运行器：进程组、读写线程、看门狗、输出上限、终止确认
    versions.py            版本探测与按发行线判断
    textjson.py            从回复文本里取 JSON
    <执行方>.py            每个执行方一个文件：spec + 命令/环境 + 事件解释 + 收尾
```

运行器的线程分工：读线程只把事件放进有界队列；调用方线程是唯一处理事件、写 meta 的地方；
看门狗线程只负责停止（超时、停止请求），期限不受落盘拖慢。正常结束读到两条流的 EOF 才冻结结果。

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
10. 执行方不能是主窗口自己：按实际启动的 agent 程序比较（注册表的 `spec.agent`；已知主窗口有自己的 agent），不按模型；未知主窗口沿用“主窗口名 == adapter 名”。
11. 启动执行方前移除明确列出的宿主标记（`hosts.HOST_MARKERS`），认证、策略、沙箱提示变量保留。
12. 启动执行方之前先在本轮登记清理记录（登记不上就不启动）；只有确认没启动、或进程组已消失 / 只剩僵尸，才清除。未清除的记录挡住这个 run 的续接（`cleanup_unconfirmed`）；自动复核只查询、不发信号；没有进程组证据的只能由用户 `release`。
13. 每次派发只探测一次执行方版本，门槛判断和启动参数用同一份结果；读不出版本一律拒绝。
14. 结果分三段记录：`status`（主结果）、`stop_reason`（停止原因，冲突 > 输出超限 > 超时）、`cleanup`（终止状态）。

## 退出码

0 完成 · 1 执行失败 · 2 参数或环境问题（未派发）· 3 需要用户决定（未派发）

## 已知限制

- 只支持 macOS / Linux（`fcntl` 文件锁）。
- 只读沙箱只限制写，不限制读。
- 只有只读审核：0.6.1 移除了写入任务（以及只服务写入的 OpenCode 执行方、外层写入沙箱和出站代理）；以后的写入档见 `docs/plans/backlog.md`。
- 能力登记（`capabilities.py`）的证据只认验收时的确切版本、平台和架构；对不上就显示“未验证”，复验入口在 0.6.2（`verify-worker`）。0.6.1 已知的未验证项和延后安排见 README 的“已知限制”。
- dsh（deepseek）不强制 JSON schema：模型偶尔输出不合法 JSON，会被记为 bad_json。
- Claude 执行方的只读靠 CLI 参数（`--safe-mode`、`--tools` 等），不是系统沙箱；企业托管策略不受控制，服务器下发的策略本地检测不到。只在已验证的 CLI 版本上启用。
- 进程组之外的逃逸进程（自己 setsid）只能从“管道还被占着”看出来；不占管道的逃逸进程检测不到。
- 回退到 0.2.0 时只恢复桥接层状态（数据目录快照、配置）；执行方自己保存的会话历史不回退。
- pdf 不转换。
- `${CLAUDE_SESSION_ID}` 不稳定或不可用时，靠对话里记下的 run_id 和 `recent_runs` 检查兜底。
