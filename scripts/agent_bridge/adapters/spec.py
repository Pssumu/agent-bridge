"""执行方注册信息：每个 adapter 声明一份静态数据（AdapterSpec），特殊行为写成 adapter 上的可选钩子。

新增一个执行方：写 adapters/<name>.py（类上带 spec），在 adapters/__init__.py 的 ADAPTERS 里登记，
再在 tests/ 里加假 CLI 和真实样本（tests/test_adapters.py 的契约测试会检查）。
setup / doctor / send / resume 都从这里读，不再各自维护名单。

可选钩子（adapter 类上）：
- detect_models(bin_path) -> (models, default_model, default_effort)   setup 探测模型
- preflight()                                                           派发前的环境检查
- env() / build_cmd() / run_round()                                     怎么调用
"""

from dataclasses import dataclass, field

TASK_NAMES = ("review", "implement")
ISOLATION_KINDS = ("sandbox", "tool_permissions")   # 系统沙箱 / 执行方自己的工具权限
REPLY_PROTOCOLS = ("enforced_schema", "text_json")   # 执行方强制 schema / 桥接层从文本里取 JSON


WRITE_GUARDS = ("seatbelt", "native_sandbox")   # 写入任务的系统级写入保护后端（见 write_guard.py）


@dataclass(frozen=True)
class TaskSpec:
    isolation: str        # ISOLATION_KINDS 之一：这个任务的读写边界靠什么保证（静态机制，不代表当前环境已验证）
    launch: str           # 权限启动配置（给人看的说明：参数、权限预设）
    # 只用于 implement：系统级写入保护后端（WRITE_GUARDS 之一）。第 4 步逐个 adapter 验收后才填；
    # 在那之前为 None 的 implement 沿用 0.4.0 行为（第 4 步起改为拒绝）。
    write_guard: str = None
    # 后端参数（观测得出、按执行方 + 版本登记）：{"mach_services": (...), "sysctls": (...),
    # "egress_hosts": (...)（模型 API 主机，执行方唯一能经出站代理到达的地方）}
    guard_params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class VersionPolicy:
    """版本门槛。floors 是各发行线（major.minor）的下限，按发行线写，不按版本号范围猜。

    - 探测失败（没启动、超时、非 0 退出、输出过多、没有版本号）一律拒绝：version_probe_failed；
    - 在已声明的发行线里、且不低于下限 → ok；
    - 比已声明的发行线都新：newer="warn" 放行并提醒；newer="reject" 当作未验证；
    - 其他（低于下限、更旧的发行线、未声明的发行线）都是未验证：version_unverified。
      allow_unverified_version 能否放行未验证版本由 override 决定；它永远放行不了探测失败。
    """
    floors: tuple                 # 例如 ("2.1.316",)，每条发行线一个
    newer: str = "reject"         # reject / warn
    override: bool = True         # allow_unverified_version 是否能放行“可解析但未验证”的版本
    probe_timeout: int = 30
    note: str = ""


@dataclass(frozen=True)
class AdapterSpec:
    id: str                       # adapter 名（配置里 workers.<名字>.adapter 的值）
    agent: str                    # 实际启动的是哪个 agent 程序（判断“不派给自己”用）
    bin_names: tuple              # PATH 里的可执行文件名
    tasks: dict                   # 任务名 → TaskSpec
    reply_protocol: str
    version_policy: VersionPolicy
    known_locations: tuple = ()   # 不在 PATH 里时的常见安装位置
    # setup 新建执行方时的默认映射：别名 → {"model_prefix": ...}（只在别名对应这个 adapter 时生效）
    setup_aliases: dict = field(default_factory=dict)


class RegistryError(Exception):
    pass


def _line(version):
    from .versions import parse
    parsed = parse(version)
    if not parsed:
        raise RegistryError(f"版本下限写错了：{version}")
    return parsed[0][:2]


def build_registry(classes):
    """构表前校验：重复 ID、别名与 ID 冲突、未知任务、任务缺隔离或启动配置、回复协议、版本线重复。
    任何一项不对就在导入时报错——声明必须可信。"""
    registry, aliases = {}, {}
    for cls in classes:
        spec = getattr(cls, "spec", None)
        if not isinstance(spec, AdapterSpec):
            raise RegistryError(f"{cls.__name__} 没有声明 spec")
        if spec.id in registry:
            raise RegistryError(f"adapter {spec.id} 登记了两次")
        if not spec.agent or not spec.bin_names:
            raise RegistryError(f"adapter {spec.id} 缺 agent 或 bin_names")
        if not spec.tasks:
            raise RegistryError(f"adapter {spec.id} 没有声明任何任务")
        for task, tspec in spec.tasks.items():
            if task not in TASK_NAMES:
                raise RegistryError(f"adapter {spec.id} 声明了未知任务 {task}")
            if not isinstance(tspec, TaskSpec) or tspec.isolation not in ISOLATION_KINDS or not tspec.launch:
                raise RegistryError(f"adapter {spec.id} 的任务 {task} 缺隔离机制或权限启动配置")
            if tspec.write_guard is not None and (task != "implement" or tspec.write_guard not in WRITE_GUARDS):
                raise RegistryError(f"adapter {spec.id} 的任务 {task} 声明了不支持的写入保护 {tspec.write_guard}")
        if spec.reply_protocol not in REPLY_PROTOCOLS:
            raise RegistryError(f"adapter {spec.id} 的回复协议不对：{spec.reply_protocol}")
        policy = spec.version_policy
        if not policy.floors or policy.newer not in ("reject", "warn"):
            raise RegistryError(f"adapter {spec.id} 的版本策略不完整")
        lines = [_line(f) for f in policy.floors]
        if len(set(lines)) != len(lines):
            raise RegistryError(f"adapter {spec.id} 的版本线重复")
        for alias in spec.setup_aliases:
            if alias in aliases:
                raise RegistryError(f"别名 {alias} 同时指向 {aliases[alias]} 和 {spec.id}")
            aliases[alias] = spec.id
        registry[spec.id] = cls
    clash = set(aliases) & set(registry)
    if clash:
        raise RegistryError(f"别名和 adapter 名冲突：{sorted(clash)}")
    return registry, aliases
