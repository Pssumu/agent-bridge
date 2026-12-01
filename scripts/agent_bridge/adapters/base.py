"""执行方 adapter 接口。

新增一个执行方 = 新建 adapters/<name>.py，实现 Adapter 并在类上声明 spec（见 spec.py），
再在 adapters/__init__.py 的 ADAPTERS 里登记。
adapter 只管“怎么调用这个 agent”：信箱布局、回执格式、会话绑定由桥接层负责。
"""

from dataclasses import dataclass, field
from typing import Callable, Optional

from ..hosts import child_env


@dataclass
class RoundRequest:
    prompt: str
    project_dir: str
    schema_path: str
    reply_tmp: str        # 执行方写最终回复的位置（桥接层校验后再发布）
    stdout_path: str
    stderr_path: str
    timeout_s: int
    model: Optional[str] = None
    effort: Optional[str] = None
    native_session_id: Optional[str] = None   # None = 新会话；否则续接
    task: str = "review"                       # review = 只读；implement = 只能写 project_dir
    on_session_id: Callable[[str], None] = lambda _sid: None
    # 执行方启动后立刻回调 {"pgid", "leader_pid", "leader_started"}（供清理记录补写进程信息）
    on_spawn: Optional[Callable[[dict], None]] = None
    # 输出上限覆盖（测试用）：{"stdout": 字节, "stderr": 字节, "frame": 字节}
    limits: Optional[dict] = None
    # 运行器在收尾时写入 {"cleanup", "stop_reason"}：中断路径（异常抛出）也能拿到终止状态
    observed: Optional[dict] = None
    # 写入任务本轮的私有临时目录（0700）；接入系统级写入保护的 adapter 把它设成 TMPDIR 等
    tmp_dir: Optional[str] = None
    # 紧挨着 Popen 之前调用（日志已打开、命令和环境已准备好）；抛异常则不启动执行方。写入任务用它最后复核范围
    pre_spawn: Optional[Callable[[], None]] = None
    # 写入任务本轮的写入保护方案（write_guard.GuardPlan，预检已通过）：运行器用它包装命令、补 TMPDIR 等
    guard: Optional[object] = None


@dataclass
class WritePrep:
    """写入任务派发前 adapter 准备好的东西（Adapter.prepare_write 返回）。"""
    state: list = field(default_factory=list)          # 执行方状态叶子（真实路径，会加进写入范围）
    guard_params: dict = field(default_factory=dict)   # 覆盖 TaskSpec.guard_params（如按模型决定的 egress_hosts）
    warnings: list = field(default_factory=list)
    # 执行方专用状态根的身份 {"path", "dev", "ino"}（有的话）：首轮登记进 meta，续接时复核
    state_root: Optional[dict] = None


@dataclass
class ReviewPrep:
    """只读审核派发前 adapter 确认过的隔离（Adapter.prepare_review 返回）。"""
    isolation: dict = field(default_factory=dict)   # 本轮实际关闭了什么（记进这一轮和 accepted 回执）
    warnings: list = field(default_factory=list)


@dataclass
class RoundResult:
    exit_code: Optional[int]
    timed_out: bool
    native_session_id: Optional[str]
    completed: bool                  # 执行方报告本轮正常结束
    diagnostics: list = field(default_factory=list)
    error: Optional[str] = None      # adapter 自身出错（如读取输出失败）
    # 会话 ID 冲突：{"first": 首个确认的 ID（续接时为预期 ID）, "got": 冲突 ID, "event": 事件类型}。
    # 运行器发现冲突时立即停止执行方进程组；native_session_id 仍返回首个确认的 ID。
    session_conflict: Optional[dict] = None
    # 不足以判失败、但主窗口应该告诉用户的迹象（例如执行方在回复里转述了沙箱报错）
    warnings: list = field(default_factory=list)
    # 输出超限：{"stream", "limit", "limit_bytes", "bytes", "truncated"}
    output_limit: Optional[dict] = None
    # 触发停止的原因：completed / session_mismatch / output_limit_exceeded / timeout / reader_failed / signal
    stop_reason: Optional[str] = None
    # 进程组终止状态：{"state": gone | zombies_only | alive | unverified, "pgid", "signals"}
    cleanup: Optional[dict] = None


class Adapter:
    spec = None   # AdapterSpec：每个子类必须声明
    # 写入任务里执行方能不能执行命令（写进给执行方的规则；真正的限制由工具权限和沙箱保证）
    implement_commands = False

    def __init__(self, worker_cfg):
        self.cfg = worker_cfg
        self.probe = None   # 本次派发的版本探测结果（只探测一次，门槛判断和启动参数共用）

    @property
    def name(self):
        return self.spec.id

    @property
    def agent(self):
        return self.spec.agent

    @property
    def tasks(self):
        return tuple(self.spec.tasks)

    @property
    def enforces_schema(self):
        """False：执行方不强制 JSON schema，桥接层会把 schema 写进提示。"""
        return self.spec.reply_protocol == "enforced_schema"

    @property
    def bin(self):
        return self.cfg.get("bin")

    def version_check(self):
        """按注册的版本策略探测一次，返回 {"status": ok | allowed | blocked, "code", "message", "probe"}。
        allowed = 未验证但放行（配置覆盖，或比已验证的发行线新且策略为 warn），要在 accepted 里提醒。"""
        from .versions import describe_floors, probe
        policy = self.spec.version_policy
        self.probe = probe(self.bin, self.env_for_version(), policy)
        p = self.probe
        floors = describe_floors(policy)
        if p.status == "probe_failed":
            return {"status": "blocked", "code": "version_probe_failed", "probe": p,
                    "message": f"读不到 {self.spec.id} 的版本（{p.reason}）：{p.text()}"}
        if p.status == "ok" and not p.newer:
            return {"status": "ok", "probe": p}
        if p.status == "ok" and p.newer:
            return {"status": "allowed", "code": "version_unverified", "probe": p,
                    "message": f"{self.spec.id} {p.version} 比已验证的版本（{floors}）新，照常派发；"
                               "如遇异常请重新实测"}
        override = self.cfg.get("allow_unverified_version") and policy.override
        msg = (f"{self.spec.id} 版本 {p.version} 不在已验证范围（{floors}，{p.reason}）；"
               "隔离方式需要重新实测")
        if override:
            return {"status": "allowed", "code": "version_unverified", "probe": p,
                    "message": msg + "。配置里开了 allow_unverified_version，照常派发"}
        hint = "。确认后可在配置里给这个执行方加 \"allow_unverified_version\": true" if policy.override else ""
        return {"status": "blocked", "code": "version_unverified", "probe": p, "message": msg + hint}

    def env_for_version(self):
        return self.base_env()

    # 除宿主标记（hosts.HOST_MARKERS）外，这个执行方还要移除的变量
    extra_env_remove = ()

    def check(self):
        """返回问题列表（空 = 可用）。"""
        return []

    def preflight(self):
        """派发前的运行环境检查（send / resume 调用，doctor 也会报告）。
        返回 None 表示没问题；否则返回 {"code", "message", "blocking", ...}：
        blocking=True 时桥接层报错（退出码 2）、不派发；False 时只在 accepted 回执里提醒（能力未验证）。"""
        return None

    def state_root_location(self, data_dir):
        """执行方专用状态根的位置（没有就返回 None）。桥接层在 prepare_write 之前用它核对已登记的身份。"""
        return None

    def write_status(self, data_dir):
        """doctor 用（版本探测之后）：写入任务的专用状态（位置、登录情况）和现在就能确定的阻塞原因
        （`blockers` 列表）；只读检查，不建目录。没有就返回 None。"""
        return None

    def prepare_write(self, data_dir, model, scope):
        """写入任务派发前（本轮 tmp 已建好、写入保护预检之前）调用：准备专用状态目录、启动参数等。
        返回 WritePrep；不能安全派发时抛 BridgeError（在 accepted 之前，走派发前回滚）。默认什么都不做。"""
        return WritePrep()

    def prepare_review(self, project_dir):
        """只读审核派发前（每轮都调用，accepted 之前）：确认执行方的隔离能可靠生效，准备本轮启动参数。
        返回 ReviewPrep；做不到可靠关闭时抛 BridgeError（走派发前回滚，不派发）。默认什么都不做。"""
        return ReviewPrep()

    def base_env(self):
        """子进程环境：继承当前环境，移除上层宿主标记（认证、策略、沙箱提示保留）。"""
        return child_env(self.extra_env_remove)

    def run_round(self, req: RoundRequest) -> RoundResult:
        raise NotImplementedError
