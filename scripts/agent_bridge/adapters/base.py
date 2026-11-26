"""执行方 adapter 接口。

新增一个执行方 = 新建 adapters/<name>.py，实现 Adapter，再在 adapters/__init__.py 的 REGISTRY 里登记。
adapter 只管“怎么调用这个 agent”：信箱布局、回执格式、会话绑定由桥接层负责。
"""

from dataclasses import dataclass, field
from typing import Callable, Optional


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


@dataclass
class RoundResult:
    exit_code: Optional[int]
    timed_out: bool
    native_session_id: Optional[str]
    completed: bool                  # 执行方报告本轮正常结束
    diagnostics: list = field(default_factory=list)
    error: Optional[str] = None      # adapter 自身出错（如读取输出失败）


class Adapter:
    name = "base"
    tasks = ("review",)
    enforces_schema = True   # False：执行方不强制 JSON schema，桥接层会把 schema 写进提示

    def __init__(self, worker_cfg):
        self.cfg = worker_cfg

    def check(self):
        """返回问题列表（空 = 可用）。"""
        return []

    def run_round(self, req: RoundRequest) -> RoundResult:
        raise NotImplementedError
