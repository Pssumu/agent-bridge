# 扩展指南

## 新增执行方（例如 Claude）

可参考已有的两个实现：`adapters/codex.py`（执行方强制 schema、有系统沙箱）和 `adapters/opencode.py`（`enforces_schema = False`，用工具权限实现只读，执行方名字 deepseek 通过 `setup.ADAPTER_ALIASES` 映射到它）。

1. 新建 `scripts/agent_bridge/adapters/<name>.py`，继承 `adapters/base.py` 的 `Adapter`：
   - `check()`：返回问题列表。
   - `run_round(req)`：按 `req.native_session_id` 新建或续接；看到会话 ID 立即调用 `req.on_session_id(sid)`；把最终回复写到 `req.reply_tmp`；stdout/stderr 写到 `req.stdout_path` / `req.stderr_path`；超时由 `req.timeout_s` 控制；返回 `RoundResult`。
   - 只读任务必须用该 agent 的只读模式。
2. 在 `adapters/__init__.py` 的 `REGISTRY` 里登记。
3. `setup.py`：在 `KNOWN_AGENTS` 加名字；需要时加模型探测。
4. `tests/` 里加一个假 CLI 和测试。
5. 更新 `README.md` 和 `references/hosts.md`。

信箱、会话绑定、schema 校验、回执都由桥接层负责，adapter 不用管。

## 新增任务类型（第二版：implement 写入模式）

- 在 `Adapter.tasks` 声明支持的任务。
- 写入只允许用户指定的唯一可写目录：用执行方的命名权限配置，禁用额外写入根和权限升级；加越界写入探针测试。
- git 项目由桥接层建独立 worktree；非 git 目录写入前必须展示路径并取得用户确认。
- 为新任务加 schema（`schemas/`）和开场白模板（`templates/`）。

## 新增主窗口

主窗口只需要能运行命令并读 stdout。在 `references/hosts.md` 写清楚它怎么等待（后台 / 前台）、是否有会话 ID（有就传 `--host-session`，并用 `--host <name>` 区分）。

## 跨设备（第二版）

计划新增 `transports/agent_hub.py`：把信写进 agent-hub 仓库对应信箱并推送，由对方设备上的 agent-bridge 取信执行、回信。执行方的会话 ID 留在执行它的设备上。只有用户授权的内容才能推送。

## 改动约定

- `SKILL.md` 每次触发都会被读入：只放触发条件、铁律、流程、路由表。新内容放 `references/`，在路由表加一行。
- 退出码和 `needs_user` 的 code 是 agent 的判断依据，改动要同步 `references/`。
- 改完跑 `python3 -m unittest discover -s tests`。
