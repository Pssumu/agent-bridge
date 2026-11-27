# 扩展指南

## 新增执行方

一个执行方 = 一个 adapter 文件（类上声明 `spec`）+ 一个假 CLI + 一份真实样本。进程管理、会话 ID 比较、
信箱、会话绑定、schema 校验、回执都由桥接层负责，adapter 不用管。

可参考已有的四个实现：`adapters/dsh.py`（权限预设 + 系统沙箱，每轮生成 patch，文本里取 JSON）、
`adapters/claude.py`（`--json-schema` 强制 schema，参数组合实现只读和隔离）、`adapters/codex.py`（强制 schema、有系统沙箱和派发前预检）、
`adapters/opencode.py`（用工具权限实现只读，文本里取 JSON）。

1. 新建 `scripts/agent_bridge/adapters/<name>.py`，继承 `adapters/base.py` 的 `Adapter`，在类上声明 `spec = AdapterSpec(...)`（见 `adapters/spec.py`）：
   - `id`（adapter 名）、`agent`（实际启动的是哪个 agent 程序，判断“不派给自己”用）、`bin_names`、`known_locations`；
   - `tasks`：每个任务一个 `TaskSpec(isolation, launch)`，`isolation` 是 `sandbox`（系统沙箱）或 `tool_permissions`（执行方自己的工具权限），`launch` 写清权限启动配置；
   - `reply_protocol`：`enforced_schema`（执行方强制 schema）或 `text_json`（桥接层把 schema 写进提示、从文本取 JSON）；
   - `version_policy`：按发行线写下限（`floors=("1.19.6",)`），`newer` 写更新的发行线是拒绝还是放行并提醒；读不出版本一律拒绝；
   - `setup_aliases`：setup 新建执行方时的默认名字（如 `deepseek-oc`）和模型前缀。
   导入时 `build_registry` 会校验：重复 ID、别名冲突、未知任务、任务缺隔离或启动配置、版本线重复。
2. 写 `check()`（可执行文件、托管配置等静态问题）、`build_cmd()`、`env()`（用 `self.base_env()`，额外要移除的变量写在 `extra_env_remove`），
   以及 `run_round(req)`：

   ```python
   def run_round(self, req):
       state = {...}
       def on_event(event, run):          # event 一定是 dict；在主线程里调用
           if sid := event.get("..."):
               if not run.session(sid, event.get("type")):   # 冲突：运行器已请求停止
                   return False
           ...                            # 记完成状态、回复文字；诊断追加到 run.diag
           return True
       run = run_stream(req, self.build_cmd(req), self.env(), on_event)
       ...                                # 收尾：把回复写进 req.reply_tmp
       return run.result(completed=...)
   ```
   运行器负责进程组、超时、中断、输出上限、确认进程退出、首个会话 ID 尽早落盘；adapter 不要自己起线程或杀进程。
   需要模型探测时加 `detect_models(cls, bin_path)`；需要派发前环境检查时加 `preflight()`。
3. 在 `adapters/__init__.py` 的 `ADAPTERS` 里登记。setup、doctor、`install.sh --check` 都从注册表读，不用再改别处。
4. `tests/`：加一个假 CLI（登记到 `tests/test_adapters.py` 的 `FAKE_CLIS`）、一份刻画脚本（`OK_SCRIPTS`），
   再用 `python3 tests/capture_fixtures.py <执行方名>` 采集真实样本。契约测试会检查这三样。
5. 更新 `README.md` 和 `references/hosts.md`（隔离方式、已实测的内容）。

## 新增任务类型（第二版：implement 写入模式）

- 在 `Adapter.tasks` 声明支持的任务。
- 写入只允许用户指定的唯一可写目录：用执行方的命名权限配置，禁用额外写入根和权限升级；加越界写入探针测试。
- git 项目由桥接层建独立 worktree；非 git 目录写入前必须展示路径并取得用户确认。
- 为新任务加 schema（`schemas/`）和开场白模板（`templates/`）。

## 新增主窗口

主窗口只需要能运行命令并读 stdout。

1. 在 `SKILL.md` 开头的表里加一行：`--host <name>` 和它的会话 ID 来源。
2. 在 `references/hosts.md` 写清楚它怎么等待（后台 / 前台）、沙箱要放行哪些操作。
3. `hosts.HOSTS` 加一项（会话标记变量；第 6 步起还有 `agent` 字段，用于“不派给自己”的检查）。
4. 把它的会话标记变量加进 `hosts.HOST_MARKERS`。

## 跨设备（第二版）

计划新增 `transports/agent_hub.py`：把信写进 agent-hub 仓库对应信箱并推送，由对方设备上的 agent-bridge 取信执行、回信。执行方的会话 ID 留在执行它的设备上。只有用户授权的内容才能推送。

## 改动约定

- `SKILL.md` 每次触发都会被读入：只放触发条件、铁律、流程、路由表。新内容放 `references/`，在路由表加一行。
- 退出码和 `needs_user` 的 code 是 agent 的判断依据，改动要同步 `references/`。
- 改完跑 `python3 -m unittest discover -s tests`。
