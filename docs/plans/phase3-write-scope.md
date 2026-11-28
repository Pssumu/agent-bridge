# agent-bridge 第三期方案 v4 定稿（0.5.0 / 0.5.x）：所有执行方都能写，读不限，写只限用户批准的目录

经 Codex（gpt-6.2-sol / high）三轮审核（run `20261127-044626-…-3a16ba` 第 5–7 轮）；第 3 轮的 5 条修正已按其给出的写法并入，未再送审。

## 目标（用户原话）

> 通过 agent-bridge 被调用的 agent 能够修改我指定的文件夹中的文件，不改其他系统文件。无论是 codex、claude code、ds，还是以后要接的 gemini 等，都应该有读写的能力。读可以随便读，但是写必须要在我同意的位置上写入。

每个执行方都支持写入任务；读取不限制；写入只能落在用户批准的目录，外加**逐项列出、窄范围**的执行方自身状态目录和本轮私有临时目录；只读审核（review）不变。

**原则**：写入边界必须是系统级（内核执行），工具权限只作第二层。哪个执行方 / 版本 / 平台的系统边界没通过验收，它的写入任务就在 accepted 之前明确拒绝，**绝不退回无保护运行**。

## 现状（v0.4.0）与 v1 实测

见 v1（`git log` 里本文件的上一版）：codex workspace-write 在本机挡住了项目外、`/tmp`、`$TMPDIR`、`.git`、联网；opencode 的工具层两种路径写法要么全拒、要么全放；opencode 和 dsh 套外层 Seatbelt 后项目外与临时目录都被拒。另：`ab-phase2-claude-read-scope`（收紧读取）与“读不限”冲突，放弃。

## 第一轮审核（Codex）后的修改

| # | 问题 | 处理 |
|---|---|---|
| 1 | Seatbelt profile 只证明了部分写入被拦；`/dev/fd`、`/dev/tty*` 开得太宽；硬链接、跨根 rename、元数据、继承的描述符、外部服务没覆盖 | 采纳。设备只留 `/dev/null`（及实测必需的最小项）；只给执行方 stdin/stdout/stderr（`close_fds`）；新增**确定性**的 Seatbelt 验收（普通 Python 进程，不靠模型），逐项覆盖见第 6 节；任何一类不能可靠限制就缩小支持范围 |
| 2 | Codex 会合并用户配置里的 `writable_roots`、续接时 `--add-dir` 与会话里的根合并；`apply_patch`、MCP、hooks 没测 | 采纳。每轮显式 `-c sandbox_workspace_write.writable_roots=[]`（清空继承）+ `-C <project>`，不用 `--add-dir`；验证首轮与续接的有效范围；实测 shell 和 `apply_patch`；关闭 MCP（`-c mcp_servers={}`，实测确认键名生效）；review 的参数不复用到 implement |
| 3 | `state_dirs` 放开整个 `~/.dsh` / OpenCode 配置目录会暴露凭据、插件、配置 | 采纳并加重：`~/.dsh/.env` 里就是 DeepSeek API key。改为**观测驱动的最小放行**：先在只放开项目和私有临时目录的 Seatbelt 下跑真实首轮 + 续接，从系统沙箱日志（`log stream --predicate 'eventMessage CONTAINS "deny(1) file-write"'`）收集被拒的写入，只放开会话库、缓存等必需的**叶子目录**；凭据、共享配置、插件目录保持只读（必要时用后置的 `deny` 规则钉死，并在确定性测试里验证规则优先级）。放行清单按执行方 + 版本登记在 spec 里 |
| 4 | Claude 留在 `tool_permissions` 与统一的系统级保证不一致；OpenCode 配置会合并、会加载项目插件 | 采纳。Claude implement 也要过 Seatbelt 验收（同样观测驱动找最小状态目录；`Edit(//绝对路径/**)` 作第二层，去掉 `Write(...)`）；验收没过则 Claude implement 在 0.5.0 拒绝（这是相对 0.4.0 的行为变化，写进升级说明）。OpenCode / 插件 / MCP / 格式化器：在 Seatbelt 里作为子进程运行，继承同一写入边界；已经独立在跑的本地服务（守护进程）不在边界内，写进已知限制，并关闭 MCP、禁用 opencode 插件加载（实测能否关） |
| 5 | 排序加锁只防死锁；父子目录、大小写别名、resume 改范围、目录被替换 | 采纳。0.5.0 **只支持一个 `--project`**（`--allow-write` 延后）；同一数据目录内的写入任务**全局串行**（一把 implement 锁 + 现有目录锁 → run 锁 → 会话锁）；校验 `realpath` + 设备号 / inode，拒绝根、主目录及其祖先、包含数据目录或在数据目录里的目录；resume 沿用原批准范围并复核目录身份，范围变了要新 run |
| 6 | 预检用宽松 profile，证明不了真实 profile；dsh 有 `--add-dir`；关掉 Linux 写入是兼容性变化 | 采纳。预检用**本轮实际的 profile** 跑一个最小探针（在私有临时目录写一个文件，再确认写项目外失败），失败就在 accepted 前报 `write_guard_unavailable`；嵌套沙箱（主窗口本身在 Seatbelt 里）单独报 `sandbox_unavailable`；dsh 将来多目录时用它自己的 `--add-dir`；Linux：`doctor` 和升级说明列出受影响的执行方 / 任务 |
| 7 | 测试偏模型驱动、只看文件是否存在；探针删固定目录、用真实状态；没有可独立验收的提交顺序 | 采纳。见第 6、7 节 |

## 第二轮审核（Codex）后的修改

| # | 问题 | 处理 |
|---|---|---|
| 1 | `(allow default)` + `(deny file-write*)` 覆盖不了所有改文件的途径（文件描述符相关修改、IPC / 本地服务代写） | 采纳。**严格 profile 改为默认拒绝**（参考 Codex 0.172.0 的 Seatbelt 基础策略结构，独立编写）：`(deny default)`，显式允许 `file-read*`、`process-exec`/`process-fork`（子进程继承同一策略）、执行方必需的网络（连 LLM API），以及**观测得出的最小 mach / IPC 服务白名单**；写入只允许写入范围内的普通文件操作；`/dev/null` 只开数据写入。凭据放在可写根之外（专用状态根本来就不包含它们），不依赖“后置 deny 覆盖”；确需重叠的地方用同一路径的允许 / 拒绝对照测试验证。某执行方在这个策略下跑不起来 → 它的 implement 保持不可用 |
| 2 | `mcp_servers={}` 是表的递归合并，清不掉继承的 MCP；MCP 还能从插件装载；hooks 没有关闭方案 | 采纳。保留 `writable_roots=[]`（数组整体替换，已确认）；MCP：读出有效配置，逐个 `-c mcp_servers.<name>.enabled=false`（实测键名），并关闭插件和 hooks；用启动时的有效配置和实际行为验证三者都没启用；无法关闭 → codex implement 不可用。说明 Codex CLI 自身保存会话、写 `-o` 回复文件属于运行时写入（在 Codex 沙箱之外，路径固定为它的会话目录和桥接层本轮目录），列为例外并展示 |
| 3 | 状态目录不应由环境变量展开产生写权限，也不应开放共享的 `~/.claude/projects` 等 | 采纳。每个执行方用**桥接专用的私有状态根**（`<数据目录>/agent-state/<执行方>/`，0700）：通过该执行方支持的环境变量（如 XDG_*、`CLAUDE_CONFIG_DIR`、`DSH_HOME`，逐个实测）把会话 / 缓存重定向进去；凭据、共享配置只读读取（不复制凭据）。环境变量只用于定位只读输入，不产生写权限。每轮校验状态叶子的真实父目录在专用根内，续接复核状态根身份。重定向后无法登录或无法续接的执行方单独评估，不扩大通用规则 |
| 4 | 统一日志不是完整清单；谓词依赖消息格式 | 采纳。诊断用 `log stream --style ndjson --predicate 'subsystem == "com.apple.sandbox.reporting" AND category == "violation"'`，先用已知会被拒的合成请求校准，再按时间窗 + 违规 PID + 测试路径关联；最小集合以专用状态根的前后差异和功能结果确认：先证明首轮 + 续接成功，再逐项去掉候选放行重跑；覆盖冷启动、已有会话、跨进程续接、缓存清空。没有日志 ≠ 没有写入 |
| 5 | 全局锁随进程崩溃释放；清理检查只看 `project_dir`；`release` 只取目录锁 | 采纳。`send`、`resume`、`release`（implement）都先取全局 implement 锁 → run 锁 → 会话锁；持锁时检查**所有** implement 待清理标记（不分项目），复核不了就拒绝；补跨项目的崩溃恢复、终态写盘失败、`release` 竞争测试；旧的按目录锁只为兼容保留 |
| 6 | 第 2 步依赖第 3 步；预检时机；测试防误判 | 采纳。第 2 步只用纯合成范围验收守卫和预检；确定性测试先确认被拒目标在同一身份下“不套沙箱时可写”（防误判），失败后核对内容、目录项、元数据都没变；补既有链接、作用域替换、`sandbox-exec` 缺失 / 嵌套失败。预检放在建好本轮临时目录之后、提交绑定和发 accepted 之前，失败走现有的派发前回滚 |

## 第三轮审核（Codex）后的修改

1. **Seatbelt 放行的准入标准**：按已验证的执行方二进制、架构和 macOS 版本维护最小权限清单。可先验证 CPU、页大小等具名 `sysctl-read`，以及同沙箱进程的查询和信号。`iokit-open`、POSIX 共享内存和信号量默认关闭，有可重复的必要性证据后才按具体类、名称和操作放行。Mach 只允许经验证的必要查询，不允许能启动外部程序、写文件、修改偏好或凭据的服务接口。回环和 Unix socket 默认拒绝，出站只限受控的模型 API 通路和必要的 DNS、TLS。用合成服务验证沙箱进程无法请求外部代写；TLS、账号查询所需的服务逐项验证，不以名称或日志命中直接放行。观察到拒绝只说明尝试过访问，不证明必要。
2. **Codex 启动参数**：每轮保留 `-c sandbox_workspace_write.writable_roots=[]`。从可信的有效配置逐个关闭继承的 MCP：通用实现用 TOML 序列化器生成一个 `mcp_servers={...}` 覆盖、逐项写 `enabled=false`、保留字面服务器名（名字含 `.` 时点路径会指错）；另传 `-c features.plugins=false`、`-c features.hooks=false`、`-c features.apps=false`，每个值作为独立 argv 元素。用含继承 MCP、插件和 hooks 的合成配置验收首轮与续接；有效配置或运行结果无法确认时不派发。（第 4 节的 `mcp_servers={}` 写法作废。）
3. **OpenCode 状态与登录**：1.19.6 用 `XDG_DATA_HOME`、`XDG_CACHE_HOME`、`XDG_CONFIG_HOME`、`XDG_STATE_HOME` 重定向基础目录，`OPENCODE_DB`（绝对路径）单独重定向 SQLite；provider 的 `auth.json` 跟随 `XDG_DATA_HOME`。0.5.0 优先验收 **provider 专用 API key** 的登录方式：四个 XDG 根都指向桥接专用位置，记录实际 SQLite 路径。复用原登录另作一个组合验收（原 `XDG_DATA_HOME` 只读 + `OPENCODE_DB` 单独重定向），首轮、跨进程续接、令牌到期都通过才声明支持。需要写回旧 OAuth 或账号状态的登录方式延期，或由用户在专用配置里单独登录后再验收。不复制共享凭据或数据库。
4. **OpenCode 启动隔离**：严格 implement 使用专用启动环境和桥接层自有配置：`OPENCODE_DISABLE_PROJECT_CONFIG=1`（跳过项目配置和项目 `.opencode`）、`OPENCODE_PURE=1`（跳过外部插件），按需 `OPENCODE_DISABLE_DEFAULT_PLUGINS=1`（选用不依赖内置插件的登录方式），不加载原主目录的 `.opencode`，禁用 MCP 和自动更新；用带无害标记的用户配置与项目配置验证插件、MCP、外部子进程都没启动。状态只授权已验收的叶子；claude 不再以共享 `~/.claude` 路径作默认候选。
5. **发布条款**：0.5.0 只启用逐项通过验收的 adapter、版本、平台和登录方式。未通过的，implement 的 `send` 和 `resume` 都在 accepted 前返回 `write_guard_unavailable`（不建新轮、不改绑定、不启动执行方），review 不受影响。dsh 与 claude 在 0.5.x 独立启用；若 opencode 未达标，0.5.0 只启用 codex。`doctor`、升级说明、旧 run 续接测试同步。“警告后照常派发”的选项作废。

## 发布分期（新增）

范围比较大，分两段发布，每段都独立完整：

- **0.5.0**：写入范围契约、默认拒绝的 Seatbelt 框架、观测工具、全局串行；启用 **codex**（原生沙箱，风险最低）和 **opencode**（专用状态根 + 严格 Seatbelt）的 implement；dsh、claude 的 implement 暂时保持 v0.4.0 行为但标记为“未通过系统级验收”并在 accepted 里警告——**或**直接拒绝（待用户选，见待定 5）。
- **0.5.x**：dsh、claude 各自完成专用状态根评估和严格 Seatbelt 验收后启用。

## 方案

### 1. 写入范围（write scope）

一次写入任务的写入范围由三部分组成，分别建模、分别展示：

- `project`：用户批准的唯一可写目录（`--project`）。
- `state`：执行方自身必需的状态叶子目录（spec 按执行方 + 版本登记，观测得出）。
- `tmp`：本轮私有临时目录 `<run>/rounds/NN/tmp`（权限 0700），设成 `TMPDIR`/`TMP`/`TEMP`；只放开这个叶子目录。

accepted 回执和 meta 记录本轮实际放行的 `write_scope`；`doctor` 显示每个执行方解析后的 `state` 路径。SKILL.md 铁律新增：主窗口只能把用户明确同意的目录作为写入任务的 `--project`；不确定先问。

### 2. 注册表

`TaskSpec` 增加 `write_guard`：`native_sandbox`（codex）/ `seatbelt`（opencode、dsh、claude，以后的 gemini / kimi）。implement 必须声明系统级 guard；`tool_permissions` 不再作为 implement 的唯一保护。`AdapterSpec` 增加 `state`：专用状态根下的叶子目录清单和重定向用的环境变量（按版本登记，观测得出），以及 mach / IPC 白名单。

### 3. 桥接层 Seatbelt（`scripts/agent_bridge/seatbelt.py`）

- profile：默认拒绝（见第二轮修改第 1 条）；写入只允许 `<project>`、`<专用状态根>`、`<tmp>` 内的普通文件操作和 `/dev/null` 的数据写入；路径 `realpath`，SBPL 字符串转义 `\` 和 `"`，含控制字符的路径直接拒绝。
- 运行器：命令前加 `/usr/bin/sandbox-exec -p <profile>`（绝对路径），`close_fds=True`，只传 stdin/stdout/stderr。
- 预检：见上表第 6 条。
- 非 macOS：seatbelt 类写入任务不可用（`write_guard_unavailable`）。

### 4. 各执行方

- **codex**（native）：`-s workspace-write -C <project> -c sandbox_workspace_write.writable_roots=[] -c ...exclude_tmpdir_env_var=true -c ...exclude_slash_tmp=true -c ...network_access=false -c approval_policy="never"`，MCP / 插件 / hooks / Apps 按第三轮修改第 2 条关闭，首轮与续接完全一致；`.git` 只读是 Codex 的能力限制，文档和回执说明（执行方不能自己提交）。
- **opencode**（seatbelt）：implement 改为 `external_directory: allow`（读不限）、读写工具 allow、bash / 联网 / 子任务 deny；外层 Seatbelt 管写入；状态、登录和启动隔离按第三轮修改第 3、4 条。
- **dsh**（seatbelt + 自身 workspace-write）：保持 patch 关 bash 等；外层 Seatbelt + 私有 TMPDIR；`~/.dsh/.env` 只读。
- **claude**（seatbelt，0.5.x）：`Edit(//<project>/**)` 第二层；外层 Seatbelt；状态用专用状态根（`CLAUDE_CONFIG_DIR` 等，逐项实测登录与续接），不以共享 `~/.claude` 作默认候选。

### 5. 并发与恢复

同一数据目录的写入任务全局串行；目录身份（设备号 + inode）在 send 时登记、resume 时复核；清理记录、变更快照照旧；快照另外对比权限位（mode），说明不覆盖扩展属性。

### 6. 验收

**确定性 Seatbelt 测试**（macOS，普通 Python 子进程，在自动生成的私有临时目录里）：在 project 内 / 外各做：新建、覆盖写、追加、截断、删除、mkdir、rmdir、rename（内→外、外→内、外→外）、硬链接（在 project 内建指向外部文件的硬链接后写入）、符号链接（建指向外部的链接后写入）、chmod、写扩展属性、`/var` 与 `/private/var` 别名、子进程和孙进程继承、继承描述符（预先打开的外部文件描述符不传给执行方）、`/dev/null` 可写、`/dev/tty` 不可写、后置 deny 规则的优先级。

**真实 CLI 边界验收**（每个执行方 + 版本，`tests/probe_write_scope.py` 手动运行，自动生成私有目录，用临时配置）：首轮 + 续接；项目内新建 / 修改；读项目外；绝对路径 / `../` / 软链接越界；`/tmp`、`$TMPDIR`；codex 额外测 `apply_patch` 和 `.git`；每项同时核对“确实发出了预期的工具调用”“拒绝原因”“磁盘结果”。证据存进 `tests/fixtures/write-scope/<adapter>/<版本>/`（脱敏）。

**端到端**：`--host codex` 派 claude / dsh / opencode，`--host claude` 派 codex / dsh / opencode，各一轮 implement + 续接；review 回归不变。

### 7. 提交顺序（每步可独立验收）

1. 写入范围契约（单 `--project` 校验、目录身份、全局串行、resume 范围不变）+ 确定性测试。
2. `seatbelt.py` + 确定性 Seatbelt 测试 + 真实 profile 预检。
3. 观测工具（收集沙箱拒绝日志）+ 各执行方最小状态清单。
4. 逐个启用 adapter：codex → opencode → dsh → claude，每个提交带该版本的真实首轮 + 续接证据。
5. SKILL.md 铁律、references、升级说明（含 Claude / Linux 的行为变化）、版本号 0.5.0。
6. 清理 `ab-phase2-claude-read-scope`、`ab-phase2-claude-cycle`。

## 待定（给用户的建议，等用户决定）

1. 状态目录：每个执行方一个桥接专用的私有状态根（`<数据目录>/agent-state/<执行方>/`）加本轮私有临时目录，启用执行方前把具体目录展示给你确认；凭据和共享配置只读。（建议接受）
2. Claude implement 也必须过系统级验收，没过就拒绝。（建议接受）
3. 0.5.0 只支持一个 `--project`，`--allow-write` 以后再加。（建议接受）
4. Linux 上没有通过验收的执行方暂时只支持 review。（建议接受）
5. 0.5.0 里 dsh、claude 还没通过系统级验收时，写入任务在 accepted 前直接拒绝（`write_guard_unavailable`），只读审核照常。（Codex 和我都建议这样；“警告后照常派发”已作废）
6. opencode 若只有 provider API key 登录方式通过完整验收，先开放这种方式，复用已有 OAuth 登录留到以后。（建议接受；你现在的 deepseek-oc 用的就是 DeepSeek 的 API key）


## 用户决定（2026-11-27）

与上文冲突时以本节和下一节为准。


| # | 决定 |
|---|---|
| 1 | **状态目录**：每个执行方一个桥接专用的私有状态根 `<数据目录>/agent-state/<执行方>/`（0700），加本轮私有临时目录 `<run>/rounds/NN/tmp`。凭据和共享配置只读，不复制凭据。**启用每个执行方之前，先把它要放开的具体目录列给 Pssumu 确认。** |
| 2 | **Claude 的写入任务也必须通过系统级（Seatbelt）验收**，没过就拒绝。这比 0.4.0 少了功能，要写进升级说明。 |
| 3 | 0.5.0 **只支持一个 `--project`**；`--allow-write`（额外的可写目录）以后再做。 |
| 4 | **本期只做 macOS。** Seatbelt 是 macOS 独有。Linux 上没通过验收的执行方暂时只支持 review。**Windows 的可部署性下一版本另行讨论方案**，本期不实现、不承诺；但实现时要把写入保护做成**可替换的后端**（`write_guard` 里 seatbelt 只是一种），不要把 macOS 细节写死在通用流程里，方便以后加 Windows 后端。 |
| 5 | 0.5.0 里 dsh、claude 还没通过系统级验收时，写入任务在 accepted 之前直接拒绝（`write_guard_unavailable`：不建新轮、不改绑定、不启动执行方），只读审核照常。“警告后照常派发”作废。 |
| 6 | **OpenCode 只用 provider API key 登录方式**（DeepSeek API key），复用已有 OAuth / 原登录的组合以后再说。opencode 的 `auth.json` 会跟着专用状态根走，所以启用时需要 **Pssumu 本人**在专用配置里填一次 DeepSeek API key：到那一步告诉 Pssumu 填在哪个文件、用什么命令，你不碰密钥，不从别处复制。 |
| A | 放弃 `ab-phase2-claude-read-scope`（收紧读取，和“读不限”冲突）。这两个遗留 worktree（另有 `ab-phase2-claude-cycle`）**只在 MacBook 上**，Studio 上没有，原方案第 7 节第 6 步由我在 MacBook 上处理，你跳过。 |
| B | 旧第三期里的 **`agent-bridge verify-worker <名字>`**（执行方升级后用户自己跑一次，确认隔离没坏，通过就把该版本记为已验证）**放进 0.5.x**，不进 0.5.0。实现时复用本期的 `tests/probe_write_scope.py` 和确定性 Seatbelt 测试，不另起炉灶。 |

## 范围调整（2026-11-28，用户确认）

- **0.5.0**：写入范围契约、Seatbelt 框架、观测工具、identity 修复；启用 **codex**、**opencode** 的 implement（opencode 先于 dsh，因为状态目录都能用环境变量重定向）。claude、dsh 的 implement 在 accepted 前拒绝（`write_guard_unavailable`）。完成标准：两个执行方都在 Claude 与 Codex 两个主窗口下测通首轮 + 续接。
- **0.5.1**：**claude implement**（测试方案先交 Codex 审，Codex 主窗口部分由用户手动安排）+ `verify-worker`。第三期到 0.5.1 才算最终完成；是否在 0.5.0 单独发版由用户决定（0.5.0 会暂时失去 0.4.0 的 Claude 写入能力）。
- **以后某一版**：dsh 作为主窗口 + dsh implement 一起做。
- 第 1 步顺带修复 identity：未知主窗口名与执行方的 adapter 名、执行方名、agent 名任一相同即视为派给自己（原来只比 adapter 名，`--host deepseek` 派 dsh 会漏过）。
- 参考源码：Orca 只读浅克隆在 `~/Documents/orca-src`（`stablyai/orca` d7807797）；其中没有 Seatbelt 相关代码。

## 第 2 步收尾时的用户决定（2026-11-28）

- **下一步优先完成**：去掉启动前（pre_spawn）的第二次硬链接扫描，每轮只在派发前扫一次；启动前只保留目录身份核对（不到 1 毫秒）。理由：启动前那次重扫只是缩短竞争窗口，用户接受这个极短空档。
- **写进 skill 介绍（第 5 步）**：
  - 执行方运行期间，沙箱外的程序并发修改可写目录（例如新建指向外部的硬链接），写入保护管不到。
  - 可写目录超过 30 万个文件或有读不了的子目录时，写入任务被拒绝（目前面向个人用户；以后用一个版本尝试修复）。
  - 可写目录里有和外部共用的硬链接时，写入任务被拒绝：主窗口要把报错里列出的文件告诉用户，由用户决定怎么处理（例如重装依赖、重新克隆），不要自己改这些文件。
- **网络**：待用户在第 3 步看过实测后决定（选项见第 3 步的汇报）。

## 网络与执行方权限分级（用户决定，2026-11-28）

- **默认级别（严格）**：执行方只能读文件、写文件（限批准的目录）、搜索文件；关掉 bash、网页搜索 / 抓取、子 agent、外部插件、项目配置、MCP、自动更新。网络只通模型 API。
- **“可执行命令”级别（要做）**：派发时显式加开关（暂定 `--allow-commands`），再开放 bash（跑测试、编译）。前提是方案 3：agent-bridge 在沙箱外起本地代理，沙箱里只能连这个代理，代理只转发到该执行方已登记的模型 API 主机。所以第 3 步把方案 3 作为重点实测；方案 3 不通，这一级就不做（方案 2 下开 bash 等于网络全开）。
- **“可联网查资料”级别（以后再说）**：会真的打开外泄通道，本期不做。
- **用户本机代理（Clash 等）**：由 agent-bridge 的代理在沙箱外接上用户代理（环境变量或 macOS 系统代理设置），沙箱里不放开本机回环。第 3 步实测系统代理模式和 TUN 模式。

## 第 3 步实测结论与用户决定（2026-11-28）

- **codex 写入任务允许执行命令（用户决定）**：上文“默认级别关掉 bash”针对的是需要网络通道的执行方（opencode 等：bash 和执行方共用同一套 Seatbelt 规则，能借通往模型 API 的通道外泄）。codex 的命令运行在它自带的 workspace-write 沙箱里：不能联网（实测连 DNS 都解析不了）、只能写批准的项目；codex 调用 OpenAI 由 codex 进程在沙箱外完成，命令碰不到。所以 codex 的 shell / apply_patch 保留，风险范围等同于“改项目里的代码”。启用时仍按第三轮修改第 2 条关闭插件、apps、hooks 和所有 MCP。
- **opencode 1.19.6 最小清单（逐项去除实测，证据 `tests/fixtures/write-scope/opencode/1.19.6/minimal-evidence.json`）**：
  - 可写：`--project`、本轮 tmp、`<状态根>/db/`（`OPENCODE_DB`）、`<状态根>/data/opencode/log/`；
  - 桥接层在沙箱外预建：`<状态根>/state/opencode/`、`<状态根>/cache/opencode/bin/rg`（从用户的 opencode 缓存复制 ripgrep；没有它 glob/grep 会去 github.com 下载，被出站代理拒绝）、`<状态根>/db/`（0700）；
  - 只读：`auth.json`（用户本人登录写入）、`config/`、状态根其余部分；
  - sysctl 只加 `hw.pagesize_compat`（Bun 缺它启动即崩溃）；mach 服务不放；网络只经出站代理到 `api.deepseek.com:443`；
  - 启动：bridge-implement（`external_directory: allow`，bash / webfetch / task 等 deny）、`snapshot:false`、关模型目录下载 / 自动更新 / LSP 下载 / 外部插件 / 项目配置 / Claude Code 配置 / 外部 skills。
- **codex 0.172.0**：`-s workspace-write` + 清空 writable_roots + 排除 TMPDIR 和 /tmp + 关网络 + `approval_policy="never"` + 关插件 / apps / hooks + 用 TOML 内联表禁用 config.toml 里的全部 MCP（派发前用同一组参数 `codex mcp list --json` 复查全部 enabled=false，否则不派发）。首轮 + 续接实测：项目内可写，/tmp、项目外、.git 被拒，不能联网。关闭插件和 MCP 后每轮输入 token 少约 28%（实测 25,526 → 18,322）。
- 第 4 步还要补的验收（Codex 第 11 轮意见第 6、7 条）：codex 的 MCP 枚举、复查、启动用同一份有效配置，带标记验证插件 / hooks / apps 未触发；经最终桥接入口做完整越界验收（绝对路径、`../`、软链接、/tmp、$TMPDIR、codex 的 apply_patch 和 .git、受控网络探针），保存工具事件、错误和磁盘差异。

## git 元数据保护与 codex 写入暂停（用户决定，2026-11-28）

- 写入任务里执行方不能写 git 元数据（git 会在用户下次执行 git 命令时、在沙箱外运行其中的程序；改动快照跳过 .git，回执里看不到）。
- **codex 写入任务在 0.5.0 暂停（方案 C，Codex 推荐、用户确认）**：codex 0.172 自带的 workspace-write 只保护项目顶层 .git，子目录仓库和项目内 hooks 目录（如 .husky/）实测都能写，而且它能执行命令。send / resume 在 accepted 前返回 write_guard_unavailable，只读审核照常。启动参数和 MCP 关闭逻辑保留并有测试；以后有能在运行时禁止写 git 元数据、经过真实验收的后端（例如 codex 提供只读子目录配置，或改由桥接层 Seatbelt + 出站代理管 codex——与开放“可执行命令”级别要解决的问题相同）再开放。
- **opencode（Seatbelt）**：拒绝写入项目里所有层级、名字不分大小写的 .git（含新建）；.git 文件 / 链接实际指向的 gitdir 和 commondir（在项目里时）；每个仓库实际生效的 hooks 目录（`git rev-parse --git-path hooks`）；项目里的裸仓库 / 独立 gitdir。无法安全保护时拒绝派发：.git 文件解析不了、hooks 目录是项目根或包含项目、扫描不完整。
- **事后检查**：执行方确认停下后，比对受保护位置的指纹（类型、权限、大小、inode、链接目标、非 objects 文件的 SHA-256）；有变化或确认不了就在回执里警告（git_metadata_changed / git_metadata_unverified）。
- 0.5.0 的写入任务因此只有 opencode（DeepSeek）可用；原定完成标准“codex、opencode 都启用”调整为 opencode。

## 第 5 步：文档与版本（2026-11-28）

- SKILL.md 铁律第 7 条：写入任务的 `--project` 只能是用户在对话里明确批准写入的目录。
- references：`implement.md` 重写（0.5.0 谁能写、专用状态目录登录、Seatbelt 边界与实测、派发前拒绝、核对 `git_metadata`、已知限制）；`errors.md` 新增 `write_guard_unavailable`、`opencode_login_required`、`project_not_allowed`、`proxy_config_invalid` 和 git 元数据警告；`sessions.md` 新增 `write_scope_changed`、`session_state_unavailable`、`implement_state_unverified`；`hosts.md` 更新 claude / dsh 写入不开放、opencode 写入、Codex 主窗口派 opencode 写入时的嵌套沙箱。
- README：0.4.0 → 0.5.0 升级说明与回退（0.4.0 和 0.5.0 不能对同一数据目录做写入任务）、数据目录多了 `agent-state/`。
- `doctor`：执行方写入任务可用时显示 `write_state`（专用状态目录、是否已登录，未登录时给出登录命令；只读检查，不建目录）。
- 版本号 0.5.0。
- 回归：`tests/fixtures/records/0.5.0/opencode-implement-meta.json` 固定样例，以后的版本必须能 show / list / find / resume；新记录必须保留样例里的全部字段。
- 第 6 步（清理 MacBook 上的两个遗留 worktree）由 claude-code-mac 处理。

## 收尾复审（Codex，2026-11-28）后的修改

10 条全部核实（前 4 条先写回归测试，在旧代码上都失败）并修复：

- git 路径判断归属前先取规范写法（`_canon_path`：最近的已存在真实目录用 `write_scope.canonical`，去掉 `/System/Volumes/Data` 前缀、修正大小写），hooks、配置、gitdir、沿途链接都按它判断。实测 Seatbelt 自己对别名和大小写的匹配没问题，漏洞只在 Python 侧的判断。
- git 配置清单改用 `git config -z --list --show-origin --includes` 解析（来源 NUL 键 LF 值 NUL），includeIf 条件里的 `=` 不再截断；路径含控制字符写不进策略 → 拒绝派发。
- `.git` 文件的 gitdir 和 commondir 原始路径只拼基准目录、不 `abspath`，`链接/../x` 里的链接交给 `walk_links` 保护。
- 跨根硬链接扫描：单个目录项 `lstat` 出错（非 ENOENT）算扫描不完整，拒绝派发。
- 登录命令用配置里的 opencode 可执行文件、所有路径 shell 引用（有 `node_bin` 时带 PATH）。
- `doctor`：`implement` 分 `unavailable` / `blocked` / `needs_project_check`，`write_state.blockers` 列出现在就能确定的阻塞（没有 Seatbelt、版本 / 架构没验收、托管配置、没登录）；只有 `needs_project_check` 才进 `available_tasks`。
- 文档：README 写清哪些拒绝在建 run 之前、哪些会留下 `not_dispatched`；升级 / 回退前用 `list --limit` 查全部 run 和 `unreadable`；回退后 0.5.0 写入 run 只能读。目录在 git 元数据里报 `write_guard_unavailable`，嵌套沙箱报 `sandbox_unavailable`。直连和经用户代理的地址保证分开写；`metadata_only` 包括 `objects/` 和超过 8 MiB 的文件。Codex 主窗口测试留言改为先看 git 元数据警告再运行 git。
- 回归：新增真实 Seatbelt 回合的记录逐层比对固定样例的字段和类型。

## 收尾复审第 2 轮（Codex）后的修改

5 条全部核实（前 3 条的新测试在旧代码上失败）并修复：

- `_canon_path` 把已存在的末级目录项换成磁盘上的真实拼写（按 lstat 身份在目录项里找），大小写别名引用的配置文件和普通文件共用 inode 时硬链接扫描能发现。
- git 会用到的路径（hooks、配置、include 目标、gitdir、沿途链接）落在其他可写根（状态叶子、本轮 tmp）里或包含它们 → 拒绝派发。
- `doctor` 用只读结构检查（`_state_dirs_ok`，和派发时 `_safe_dirs` 同样的规则）确认状态目录各级是本用户的真实目录，链接 → `blocked`、不报已登录。
- 回归测试补上稳定列表的内容断言；README / errors.md 错误码表述修正。

## 收尾复审第 3 轮（Codex）后的修改

3 条全部核实（新测试在旧代码上失败）并修复：

- `_entry_name` 按 APFS 的名字等价（Unicode NFD + casefold）找候选目录项，再核对 lstat 身份；路径存在却对不上唯一一项 → 拒绝派发。（macOS 上 git 默认 `core.precomposeunicode=true` 会把名字转回组合写法，用户关掉它时才会出现分解写法。）
- `<gitdir>/commondir` 指针文件本身（可能是链接）也交给 `walk_links` 保护：落在项目里拒写并审计，落在状态叶子 / 本轮 tmp 里拒绝派发。
- `doctor`：状态目录结构不合规时不给登录命令，只报阻塞原因。
