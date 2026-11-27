"""执行方 adapter 接口。

新增一个执行方 = 新建 adapters/<name>.py，实现 Adapter，再在 adapters/__init__.py 的 REGISTRY 里登记。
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


@dataclass
class RoundResult:
    exit_code: Optional[int]
    timed_out: bool
    native_session_id: Optional[str]
    completed: bool                  # 执行方报告本轮正常结束
    diagnostics: list = field(default_factory=list)
    error: Optional[str] = None      # adapter 自身出错（如读取输出失败）
    # 会话 ID 冲突：{"first": 首个确认的 ID（续接时为预期 ID）, "got": 冲突 ID, "event": 事件类型}。
    # adapter 发现冲突要立即停止执行方进程组；native_session_id 仍返回首个确认的 ID。
    session_conflict: Optional[dict] = None
    # 执行方自身的基础设施故障（例如它的只读沙箱没套上）：{"code": ..., "message": ..., ...}。
    # 只放 adapter 能可靠识别的信号；执行方业务上回 verdict=blocked 不算。
    infrastructure_error: Optional[dict] = None
    # 不足以判失败、但主窗口应该告诉用户的迹象（例如执行方在回复里转述了沙箱报错）
    warnings: list = field(default_factory=list)
    # 输出超限：{"stream", "limit", "limit_bytes", "bytes", "truncated"}
    output_limit: Optional[dict] = None
    # 触发停止的原因：completed / session_mismatch / output_limit_exceeded / timeout / reader_failed / signal
    stop_reason: Optional[str] = None
    # 进程组终止状态：{"state": gone | zombies_only | alive | unverified, "pgid", "signals"}
    cleanup: Optional[dict] = None


class Adapter:
    name = "base"
    tasks = ("review",)
    enforces_schema = True   # False：执行方不强制 JSON schema，桥接层会把 schema 写进提示

    def __init__(self, worker_cfg):
        self.cfg = worker_cfg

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

    def base_env(self):
        """子进程环境：继承当前环境，移除上层宿主标记（认证、策略、沙箱提示保留）。"""
        return child_env(self.extra_env_remove)

    def run_round(self, req: RoundRequest) -> RoundResult:
        raise NotImplementedError
