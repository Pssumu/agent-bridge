# 扩展指南

## 新增执行方

可参考已有的四个实现：`adapters/dsh.py`（权限预设 + 系统沙箱，每轮生成 patch 关掉多余插件，不强制 schema）、`adapters/claude.py`（`--json-schema` 强制 schema，参数组合实现只读和隔离）、`adapters/codex.py`（执行方强制 schema、有系统沙箱）和 `adapters/opencode.py`（`enforces_schema = False`，用工具权限实现只读，执行方名字 deepseek 通过 `setup.ADAPTER_ALIASES` 映射到它）。

1. 新建 `scripts/agent_bridge/adapters/<name>.py`，继承 `adapters/base.py` 的 `Adapter`：
   - `check()`：返回问题列表。
   - 环境用 `self.base_env()`（已移除宿主标记）；需要额外移除的变量写在 `extra_env_remove`。
   - `run_round(req)`：按 `req.native_session_id` 新建或续接；看到会话 ID 立即调用 `req.on_session_id(sid)`；出现不一致的会话 ID 时立即停止进程组并填 `RoundResult.session_conflict`；把最终回复写到 `req.reply_tmp`；stdout/stderr 写到 `req.stdout_path` / `req.stderr_path`；超时由 `req.timeout_s` 控制；返回 `RoundResult`。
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

主窗口只需要能运行命令并读 stdout。

1. 在 `SKILL.md` 开头的表里加一行：`--host <name>` 和它的会话 ID 来源。
2. 在 `references/hosts.md` 写清楚它怎么等待（后台 / 前台）、沙箱要放行哪些操作。
3. `setup.KNOWN_HOSTS` 加名字；如果它也能当执行方，adapter 名要和主窗口名一致，这样“不派给自己”的检查才能生效。
4. 把它的会话标记变量加进 `hosts.HOST_MARKERS`。

## 跨设备（第二版）

计划新增 `transports/agent_hub.py`：把信写进 agent-hub 仓库对应信箱并推送，由对方设备上的 agent-bridge 取信执行、回信。执行方的会话 ID 留在执行它的设备上。只有用户授权的内容才能推送。

## 改动约定

- `SKILL.md` 每次触发都会被读入：只放触发条件、铁律、流程、路由表。新内容放 `references/`，在路由表加一行。
- 退出码和 `needs_user` 的 code 是 agent 的判断依据，改动要同步 `references/`。
- 改完跑 `python3 -m unittest discover -s tests`。
