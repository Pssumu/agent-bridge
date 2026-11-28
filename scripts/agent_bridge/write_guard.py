"""写入保护（write guard）：写入任务的系统级写入边界，做成可替换的后端。

通用流程只认这里的接口，不碰平台细节：
- adapter 在 implement 的 TaskSpec 里声明 write_guard（后端名）；
- 桥接层在本轮私有临时目录建好之后、派发登记（发 accepted）之前调用 prepare(scope, ...)：
  后端生成本轮策略并用它做预检，失败就在 accepted 之前报错（write_guard_unavailable / sandbox_unavailable），
  走现有的派发前回滚；
- 运行器启动执行方时用 plan.wrap(cmd) 包装命令、用 plan.env(env) 补环境变量（TMPDIR 等指向本轮 tmp）。

后端：
- seatbelt：macOS 的 Seatbelt（seatbelt.py），桥接层在外面套一层默认拒绝的 sandbox-exec。
- native_sandbox：执行方自带、由 adapter 参数打开的沙箱（如 codex 的 workspace-write）；桥接层不再套一层，
  只设 TMPDIR 等。adapter 自己负责把写入范围传给执行方。
以后的 Windows 等后端在这里登记，通用流程不用改。
"""

from dataclasses import dataclass, field

from . import seatbelt
from .errors import BridgeError

TMP_VARS = ("TMPDIR", "TMP", "TEMP")


@dataclass
class GuardPlan:
    """本轮的写入保护方案（预检已通过）。"""
    kind: str
    tmp: str
    prefix: list = field(default_factory=list)     # 加在执行方命令前面的部分（如 sandbox-exec -p <profile>）
    warnings: list = field(default_factory=list)   # 不拦派发、但要告诉用户的情况（进 accepted 回执）
    detail: dict = field(default_factory=dict)     # 记进 meta 的这一轮（不含 profile 全文）

    def wrap(self, cmd):
        return [*self.prefix, *cmd]

    def env(self, env):
        out = dict(env)
        for var in TMP_VARS:
            out[var] = self.tmp
        return out

    def describe(self):
        return dict({"kind": self.kind, "preflight": "ok"}, **self.detail)


class SeatbeltGuard:
    kind = "seatbelt"

    def prepare(self, scope, probe_dir, params=None, skip_dirs=()):
        """scope：本轮写入范围 {"project", "state": [...], "tmp"}；probe_dir：范围外、桥接层自己的目录（本轮目录），
        预检用它确认“范围外写不进去”。params：adapter 登记的 {"mach_services", "sysctls", "outbound"}。"""
        params = params or {}
        roots = [scope["project"], *scope.get("state", []), scope["tmp"]]
        profile = seatbelt.build_profile(roots, mach_services=params.get("mach_services", ()),
                                         sysctls=params.get("sysctls", ()), outbound=params.get("outbound", ()))
        seatbelt.preflight(profile, scope["tmp"], probe_dir)
        warnings = []
        linked, complete = seatbelt.hardlinked_files(scope["project"], skip_dirs)
        if linked:
            warnings.append("[hardlinks_in_project] 可写目录里有链接数大于 1 的文件（例如 "
                            + "、".join(linked[:3]) + ("" if complete else " 等") +
                            "）：它们可能和目录外的文件是同一份，经这些路径写入会改到外面")
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], prefix=seatbelt.wrap([], profile), warnings=warnings,
                         detail={"backend": "sandbox-exec", "roots": [*roots]})


class NativeSandboxGuard:
    kind = "native_sandbox"

    def prepare(self, scope, probe_dir, params=None, skip_dirs=()):
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], detail={"backend": "adapter"})


GUARDS = {g.kind: g for g in (SeatbeltGuard(), NativeSandboxGuard())}


def get_guard(kind, worker=None):
    guard = GUARDS.get(kind)
    if not guard:
        raise BridgeError("write_guard_unavailable",
                          f"执行方 {worker or '?'} 的写入任务没有可用的系统级写入保护，不派发；只读审核不受影响",
                          worker=worker, write_guard=kind)
    return guard
