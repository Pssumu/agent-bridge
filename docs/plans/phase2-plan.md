# agent-bridge 第二期方案（0.4.0，定稿）

经 Codex 三轮审核（run `20261127-044626-审核-agent-bridge-第二期方案-公共进程运行器-执行方注册信息集中-3a16ba`）。第 3 轮剩余的 3 条 high、2 条 medium、1 条 low 已按其给出的写法并入本稿，未再送审。

分支 `feat/phase2`，回退 tag `pre-phase2` 指向 `a673a24`（v0.3.1）。目标：公共进程运行器、执行方注册信息集中、agent 身份字段。默认执行方偏好、主窗口 skill 目录、自定义主窗口、ACP adapter 不在本期。

每一步随实现一起提交对应测试和错误码文档；每一步单独通过全部测试。回退按依赖逆序；整期回退用 `pre-phase2`，并在确认没有遗留执行方进程后再切换安装版本。

## 提交顺序

### 1. 刻画现状的测试 + 基线样本（不改实现）
- 四个 adapter 各自的会话 ID 来源（Codex `thread.started.thread_id`、Claude 顶层字段、dsh `session`/`final.sessionId`、OpenCode 顶层 `sessionID`）；续接时没回显预期 ID → `no_session_id`；冲突优先级；`on_session_id` 的持久化时机。
- 合法 JSON 但不是对象的帧在各 adapter 的现有行为，先锁住现状。
- 完成条件（Codex `turn.completed`、Claude 恰好一条成功 `result`、OpenCode 最后 `step_finish.reason == stop`、dsh final）。
- 版本门槛的现有差异（Claude 覆盖时放行无法解析的输出、dsh 拒绝；dsh 两次探测与退回路径）。
- **四个 adapter 的脱敏基线样本随本步提交**（用真实 CLI 各跑一次首轮 + 续接，脱敏后存 `tests/fixtures/<adapter>/<版本>/`）。测试实际回放样本，核对会话 ID、完成状态和回复提取。
- 注册表契约测试：枚举 `REGISTRY`，每个 adapter 必须有假 CLI 和至少一份回放样本。

### 2. 纯抽取 `adapters/runner.py`（行为不变）
- `run_round` 仍是每个 adapter 的编排入口：adapter 准备命令、环境、cwd、协议状态；逐行回调只报告它认可的会话 ID、完成状态或停止请求。
- 运行器：spawn 新进程组、一次性写 stdin 后关闭、读 stdout、比较会话 ID、超时和中断、收进程、关管道。**stderr 保持现有接线（直接写文件）**，到第 4 步再改。
- 收尾留在 adapter：dsh 先写 profile 补丁、Codex 用 `-o`、Claude“恰好一条成功 result”、OpenCode 和 dsh 共用 `adapters/textjson.py` 的 `extract_json`。不再借用 `CodexAdapter._stop` / `_group_alive`。
- 不提供运行中写 stdin 的接口。

### 3. 统一畸形帧处理（单独提交，有意改变行为）
- 合法 JSON 但不是对象的帧一律忽略并记 diagnostics；二进制原样落盘。

### 4. 进程终止、记录写入顺序、输出上限
**单一写入者。** 读线程只把事件放进队列，不碰 `meta.json`；由运行器所在的监督路径（主线程）消费事件，首次有效会话 ID 立即经同一个记录写入路径落盘（保留“尽早落盘”约定）。读线程此后不再拥有修改元数据或本轮结果的能力（它只持有队列的写端）。
- 正常结束：必须消费到 stdout 和 stderr 的 EOF（或明确的读失败）再冻结结果，不丢队列里最后的会话 ID、完成帧或超限通知。
- 取消：冻结已消费的完整事件，之后只回收管道。
- 事件队列有界；停止请求和超限通知走独立的可唤醒路径，不排在普通事件后面。
- TERM、KILL 和进程组复核的期限独立于落盘等待：会话 ID 落盘（含 `fsync`）阻塞时，终止监督照常按期限执行。

**终止。** 一个监督路径负责从 spawn 到收尾的中断保护和幂等停止。终止状态四种：组已消失 / 只剩已确认的僵尸 / 仍有活进程 / 无法验证；`pgrep` 失败不当空组。独立有界的清理期限：TERM → 等待 → KILL → 复核进程组 → 回收管道；不关闭仍被阻塞读取持有的管道。

**结果三段记录。** meta 和 final 分别记：
- `status`：主结果（completed / failed / timeout / interrupted）；
- `stop_reason`：触发停止的原因（`session_mismatch` / `output_limit_exceeded` / `timeout` / `signal` / `completed` …）；
- `cleanup`：`{"state": "gone" | "zombies_only" | "alive" | "unverified", "pgid": ..., "deadline_s": ...}`。

归类：
- 只对“取消前已观察到的完整事件”排优先级：`session_mismatch` > `output_limit_exceeded` > `timeout` > 其他。
- SIGINT / SIGTERM 在运行或清理期间到达：`status = interrupted`，退出码沿用 130 / 143；已观察到的冲突或超限保留在 `stop_reason` 和 `error` 里，不丢。
- 正常完成事件已收到、但进程组无法确认退出：`status = failed`，主失败码 `termination_unverified`，不发布成功回复。只有这种“除了终止都正常”的情况用它当主失败码；其他情况它只出现在 `cleanup` 里。

**清理记录（启动前登记，确认停止后才清除）。**
- 启动执行方**之前**，在本轮记录里持久化一条清理记录 `cleanup_pending = {"id": <标记 ID>, "round": N, "pgid": null, "leader_pid": null, "leader_started": null, "since": ...}`；登记失败就不启动。拿到进程组信息后补写 pgid、领头 PID 和启动时间。只有确认“没启动”或“已停止”（组已消失 / 只剩僵尸）后才清除。
- `cleanup_pending` 是独立的轮次标记，不写进主 `status`；原 `status`、`stop_reason`、`cleanup` 照常保留。
- 新版轮次在登记后异常退出、或终态写盘失败：下一次读到未清除的记录，一律按 `cleanup_pending` 处理（不再像现在那样把残留的 running 轮次直接标成中断后续接）。缺少进程组证据时保留标记，等人工核实。旧版（无清理记录）的轮次保留现有兼容路径。
- **自动解除只在两种情况下执行**：确认记录的 PGID 已不存在；或完整查询确认该组只剩僵尸。领头 PID 和启动时间只用于诊断。组里仍有活进程、查询失败、身份无法确认时一律保留标记。复核只查询，**禁止向历史 PGID 发信号**。
- 未解除时，对这个 run 的任何 `resume` 都拒绝：退出码 3、`cleanup_unconfirmed`，回执附标记 ID、轮次号、pgid、领头命令行；不建新轮、不改绑定、不启动执行方。
- 人工解除：用户核实后运行 `agent-bridge release --run <id> --marker <标记 ID>`，标记 ID 必须匹配，在同一组锁下重读后清除，记录解除时间和方式，保留原轮失败证据。迟到的 release 不会清掉之后新生成的标记。
- `clean` 跳过仍有未解除标记的 run。
- 回退说明：旧版能读这些记录，但回退后派发前必须先处理完所有未解除标记。

**implement 的目录锁。**
- 同一数据目录下，implement 的 `send` 和 `resume` 按规范化 `project_dir`（realpath）共用目录锁 `<数据目录>/locks/dir-<hash>.lock`。
- 锁内复查该目录上所有 implement run 的清理记录，有未解除的就拒绝（`cleanup_unconfirmed`，附对应 run 和标记）。`--new`、更换 worker 都不绕过。
- 目录锁一直持有到本轮执行方终止已确认，或未确认状态已持久写好。
- 锁顺序固定：**目录锁 → run 锁 → 会话锁**（会话锁只在短暂的绑定读改写时持有）。review 任务不取目录锁。
- 独立的 review `send` 可以继续；如果这个目录还有未解除的 implement 标记，accepted 的 `warnings` 提醒“文件内容可能还在被遗留的写入进程修改”。

**run 锁：** 终止确认（或未确认状态已持久写好）之后才释放，不无限持锁。

**改动快照。** implement 在终止确认前不取改动后快照。确认不了时 meta 和 final 都写 `changes: {"final": false}`，省略 added / modified / deleted 三个列表；final 回执在中断路径也带 `changes`。同步更新 `references/implement.md`。

**输出上限（首轮试值，用真实长轮次样本校准后固定）。** stdout 8 MiB、stderr 8 MiB、单帧 2 MiB；stderr 本步改为管道并发消费。按块计原始字节，在解码和拼接前限长；截断帧不交给解析器；保留限额内的原始证据。超限 → `status=failed`、退出码 1、`stop_reason=output_limit_exceeded`，附流名、限额、截断状态。core 读 `reply_tmp` 前加 2 MiB 读取上限，超限记 `reply_too_large`。

**新增用例。** 启动和收尾阶段的中断；清理途中再次收到中断；忽略 TERM 的子进程；孙进程占着管道；stderr 洪泛；无换行 stdout 洪泛；有效回复之后才超限；进程退出时队列里还有完成帧；`on_session_id` 落盘阻塞时遇到超时；终止验证失败后立即续接（确认没有启动第二个执行方、没建新轮、没改绑）；终态落盘失败后立即续接；自动复核：领头已退出但子进程仍活着（保留）、启动时间不匹配（保留）、查询失败（保留）、组消失（解除）、只剩僵尸（解除）；`release` 标记 ID 不匹配被拒；`clean` 跳过待清理 run；同目录 implement 的 send 和 resume 都被拒、两个并发派发只有一个通过、`--new` 和换 worker 不绕过；review send 收到提醒。

### 5. 注册表与版本策略
**静态注册数据**（每个 adapter 一份）：`id`、`agent`、`bin_names`、`known_locations`、`setup_aliases`、`tasks`、每个任务的 `isolation`（`sandbox` / `tool_permissions`）和权限启动配置、`reply_protocol`（`enforced_schema` / `text_json`，取代 `enforces_schema`）、`version_policy`。
**可选钩子：** 模型发现、环境、权限启动参数、预检、每轮准备（dsh 补丁）。
**构表前校验：** 重复 adapter ID、内置别名与内置 ID 冲突、未知任务、任务缺 `isolation` 或权限配置、版本线重复或重叠；导入时报错。send、resume、doctor 共用同一能力来源，运行时只取“声明 ∩ 实际可用”。
`setup.KNOWN_AGENTS` / `KNOWN_LOCATIONS` / `ADAPTER_ALIASES` 删掉，从注册表取；`KNOWN_HOSTS` 从 `hosts.HOSTS` 取。

**别名：** 显式 `--adapter 名字=adapter` > 已有配置 > 内置别名 > 同名 adapter。别名只在 setup 新建执行方时生效，运行时不重新解析。`MODEL_PREFIX` 挂到“别名 + adapter”组合。

**版本策略（逐个 adapter 写明）：**

| adapter | 默认放行 | `allow_unverified_version` 覆盖 | 权限启动方式 |
|---|---|---|---|
| codex | 低于 0.172.0 或探测失败拒绝；0.172.x 达到下限放行；更新的发行线放行并在 accepted 写 `version_unverified` 警告。理由：只读来自 OS 沙箱，派发前有嵌套沙箱预检（仅 macOS） | 不改变 Codex 的下限 | `-s read-only` + 现有预检；doctor 分别显示版本状态和沙箱预检状态 |
| claude | 2.1.x 且 ≥ 2.1.316 | 放行可解析但未验证的版本；探测失败一律拒绝（取消现有放行，写进升级说明） | 现有隔离参数 |
| dsh | 0.2.x 且 ≥ 0.2.2-rc.5（预发行单独表达） | 放行可解析但未验证；已识别的旧版在覆盖后保留“仅环境变量”启动兼容 | ≥ 权限开关版本用参数，否则环境变量；同一份探测结果决定 |
| opencode | 1.19.x 且 ≥ 1.19.6（新增硬门槛） | 放行可解析但未验证 | 临时 agent 的工具权限 |

- 每次派发只探测一次，同一份结果用于门槛和启动参数；删除 dsh 第二次探测及其失败回退。
- `version_probe_failed`、被拒的 `version_unverified` 都在 accepted 之前，退出码 2；被放行的 `version_unverified` 只是 warning。
- 用例：下限、跨发行线、预发行、覆盖、探测失败各一条，四个 adapter 都覆盖。

**doctor：** 每个执行方分开显示静态机制（`isolation`）和动态状态（版本 ok / unverified-allowed / unverified-blocked / probe_failed、沙箱预检结果、哪些任务当前可用）。不把机制标签写成“已验证”。

**install.sh --check：** 继续自己检查 Python ≥ 3.9、git 和运行器依赖的系统工具（`pgrep`、`ps`），保留现有退出语义。Python 可用时调用源码入口 `$SRC/scripts/agent-bridge setup --detect --no-models`（新增 `--no-models`，跳过模型发现）枚举执行方，不调 PATH 上可能是旧版的 `agent-bridge`。Python 不可用时仍报告必需项，执行方枚举标记为跳过。用例：首次安装、PATH 里有旧版、Python 低于 3.9、必需工具缺失、选装执行方缺失。

### 6. agent 身份字段
- 规范 `agent` 由注册项提供：`codex → codex`、`claude → claude`、`dsh → deepseek`、`opencode → opencode`。配置里写的 `agent` 必须与 adapter 注册值一致，否则 setup 拒绝、运行时 `bad_config`。
- 旧配置缺字段：内存中按 adapter 推断，不回写。
- `hosts.HOSTS` 每项加 `agent`（`claude → claude`、`codex → codex`）。**已知主窗口比较规范 agent；未知主窗口回退到原 `host == adapter_id` 规则**（保住 `--host dsh` 派 dsh 被拒的现有行为）。
- “自己”= 同一个 agent 程序。OpenCode 里选 Kimi 模型，程序是 opencode，允许。
- send、resume、setup 默认选择共用同一判断函数。setup 保存前校验最终配置里的**全部** worker（含没列出的），显式改绑以新 adapter 的规范值为准。
- 新 run 的 meta 写 `agent`；旧 run 缺字段只比较 adapter，不回填。
- resume：归属检查最先；（implement 先取目录锁）持 run 锁重读后，依次检查 `cleanup_pending`、adapter 和 agent，再建轮次目录、登记绑定。`worker_changed` 退出码 2，附原值和当前值。
- 用例：未知 `dsh` 主窗口、OpenCode 选 Kimi 模型、未列出 worker 的无效 `agent`、旧 run 不回填。

### 7. 收尾
- 发版前用四个真实 CLI 补齐发版验证样本（首轮 + 续接），验证 review 写入被拒、implement 越界被拒。
- 演练：copy 重新安装、link 指向切换、v0.3.1 读取 0.4.0 写的记录（含 `cleanup_pending`、`stop_reason`、`cleanup` 新字段——旧版应忽略）；升级前备份配置。
- 更新 `docs/extending.md`、`references/errors.md`（`termination_unverified`、`cleanup_unconfirmed`、`output_limit_exceeded`、`reply_too_large`、`version_probe_failed`、`version_unverified`）、`references/sessions.md`（`cleanup_unconfirmed` 怎么问用户、`release --marker`）、`references/implement.md`、`references/setup.md`、升级说明；版本号 0.4.0；0.3.1 存进历史库。
