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

import os
import subprocess
from dataclasses import dataclass, field

from . import egress_proxy, seatbelt
from .errors import BridgeError

TMP_VARS = ("TMPDIR", "TMP", "TEMP")


@dataclass
class GuardPlan:
    """本轮的写入保护方案。"""
    kind: str
    tmp: str
    prefix: list = field(default_factory=list)     # 加在执行方命令前面的部分（如 sandbox-exec -p <profile>）
    warnings: list = field(default_factory=list)   # 不拦派发、但要告诉用户的情况（进 accepted 回执）
    detail: dict = field(default_factory=dict)     # 记进 meta 的这一轮（不含 profile 全文）
    # ok：桥接层用本轮实际策略做过预检；adapter_managed：执行方自带沙箱，桥接层没有验证（由 adapter 负责）
    preflight: str = "ok"
    # True：代理变量由写入保护接管（Seatbelt：执行方只能连本轮出站代理）；False：执行方自己联网（codex 在
    # 它的沙箱外调 OpenAI），保留用户的代理设置
    manage_proxy_env: bool = True
    # 紧挨着启动执行方之前再核对一次（抛 BridgeError 则不启动）：各可写根的身份没变。
    # 只能缩短竞争窗口：派发后新出现的外部硬链接、执行期间宿主侧的并发修改都不在保护范围内（已知限制）。
    recheck: object = None
    proxy: object = None   # 出站代理（egress_proxy.EgressProxy）；None = 执行方完全没有网络

    def wrap(self, cmd):
        return [*self.prefix, *cmd]

    def env(self, env):
        """执行方的环境：TMPDIR 等指向本轮 tmp；代理变量一律改成本轮出站代理（没有代理时删掉，
        免得执行方去连用户的代理端口——沙箱也不会放行）。"""
        if self.manage_proxy_env:
            out = {k: v for k, v in env.items() if k not in egress_proxy.PROXY_ENV + egress_proxy.NO_PROXY_ENV}
        else:
            out = dict(env)
        for var in TMP_VARS:
            out[var] = self.tmp
        if self.proxy is not None:
            for var in egress_proxy.PROXY_ENV:
                out[var] = self.proxy.url
        return out

    def close(self):
        """本轮结束（或派发前失败）时调用：停掉出站代理。可以重复调用。"""
        if self.proxy is not None:
            self.proxy.stop()   # 每条放行 / 拒绝都记在本轮目录的 egress.log 里

    def describe(self):
        return dict({"kind": self.kind, "preflight": self.preflight}, **self.detail)


def _unavailable(message, **details):
    return BridgeError("write_guard_unavailable", message, **details)


def git_protections(project):
    """项目里不能让执行方写的 git 位置（用户决定，2026-11-28）：git 会在用户下次执行 git 命令时、在沙箱外自动运行
    其中的程序（hooks、config 里的 core.fsmonitor / core.hooksPath / 别名 / filter 等），还能改远程地址和历史。
    - 项目里所有层级的 .git（目录或文件；含新建）；
    - core.hooksPath 指向项目里的目录时（如 husky 的 .husky/），那个目录。
    返回 (正则列表, 目录列表, 给人看的说明)。"""
    regexes = [f"^{seatbelt.regex_path(project)}/(.*/)?\\.git(/|$)"]
    subpaths, shown = [], [".git（所有层级）"]
    try:
        p = subprocess.run(["git", "-C", project, "config", "--get", "core.hooksPath"], capture_output=True,
                           text=True, timeout=5, stdin=subprocess.DEVNULL)
        hooks = p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        hooks = ""
    if hooks:
        path = os.path.realpath(os.path.join(project, os.path.expanduser(hooks)))
        if path != project and os.path.commonpath([path, project]) == project:
            subpaths.append(path)
            shown.append(os.path.relpath(path, project) + "（core.hooksPath）")
    return regexes, subpaths, shown


class SeatbeltGuard:
    kind = "seatbelt"

    def prepare(self, scope, probe_dir, params=None, registered=None):
        """scope：本轮写入范围 {"project", "state": [...], "tmp"}；probe_dir：范围外、桥接层自己的目录（本轮目录），
        预检用它确认“范围外写不进去”；registered：project 登记时的 {"path", "dev", "ino"}。
        params：adapter 登记的 {"mach_services", "sysctls", "egress_hosts"}。egress_hosts 非空时起一个出站代理，
        沙箱里只放行连它；代理只转发到这些主机的 443 端口（见 egress_proxy.py）。
        策略、预检和回执用的是同一组已登记的真实路径：生成策略前后都核对目录身份。"""
        params = params or {}
        roots = list(dict.fromkeys([scope["project"], *scope.get("state", []), scope["tmp"]]))
        ids = self._identities(roots)
        if registered and (registered.get("path") != scope["project"] or
                           ids[scope["project"]] != (registered.get("dev"), registered.get("ino"))):
            raise _unavailable("可写目录和登记的不是同一个目录，不生成写入保护策略", project=scope["project"])

        def same_roots():
            if self._identities(roots) != ids:
                raise _unavailable("生成写入保护策略期间或之后可写目录变了（被替换或移动），不启动", roots=roots)

        # 硬链接每轮只在这里（派发前）扫一次；扫描可能要一两秒，扫完核对一次目录身份
        self._check_hardlinks(roots)
        same_roots()
        proxy = None
        hosts = params.get("egress_hosts", ())
        try:
            if hosts:
                try:
                    proxy = egress_proxy.EgressProxy(hosts, log_path=os.path.join(probe_dir, "egress.log"))
                except egress_proxy.ProxyConfigError as exc:
                    raise BridgeError("proxy_config_invalid", str(exc)) from None
                proxy.start()
            deny_regexes, deny_subpaths, protected = git_protections(scope["project"])
            profile = seatbelt.build_profile(roots, mach_services=params.get("mach_services", ()),
                                             sysctls=params.get("sysctls", ()),
                                             proxy_port=proxy.port if proxy else None,
                                             deny_regexes=deny_regexes, deny_subpaths=deny_subpaths)
            seatbelt.preflight(profile, roots, probe_dir, proxy_port=proxy.port if proxy else None)
            same_roots()
        except BaseException:
            if proxy is not None:
                proxy.stop()
            raise
        detail = {"backend": "sandbox-exec", "roots": roots, "protected": protected}
        if proxy is not None:
            detail["egress"] = proxy.describe()
        # 启动前（pre_spawn）只再核对目录身份（不到 1 毫秒），不重扫硬链接：派发前到启动之间新出现的
        # 外部硬链接不在保护范围内（用户接受的极短空档，见方案文档“第 2 步收尾时的用户决定”）
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], prefix=seatbelt.wrap([], profile),
                         warnings=list(proxy.warnings) if proxy else [], detail=detail, recheck=same_roots,
                         proxy=proxy)

    @staticmethod
    def _check_hardlinks(roots):
        linked, complete = seatbelt.external_hardlinks(roots)
        if not complete:
            raise _unavailable("可写目录太大（文件超过扫描上限）或有读不了的子目录，确认不了里面有没有和目录外共用的"
                               "硬链接，不派发", roots=roots, limit=seatbelt.HARDLINK_SCAN_LIMIT)
        if linked:
            raise _unavailable("可写目录里有和目录外文件共用 inode 的硬链接：系统沙箱按路径判断，经这些路径写入会改到"
                               "外面那份，不派发。请让用户处理这些文件（例如复制一份替换硬链接）后再试",
                               hardlinks=linked[:5])

    @staticmethod
    def _identities(roots):
        out = {}
        for root in roots:
            if os.path.realpath(root) != root:
                raise _unavailable(f"可写目录不是真实路径（路径里有链接）：{root}", path=root)
            try:
                st = os.stat(root)
            except OSError as exc:
                raise _unavailable(f"读不到可写目录：{root}（{exc.strerror}）", path=root) from None
            out[root] = (st.st_dev, st.st_ino)
        return out


class NativeSandboxGuard:
    """执行方自带的沙箱：写入范围由 adapter 通过启动参数传给执行方，桥接层不套外层、也不声称预检通过。
    adapter 启用前必须有该执行方 + 版本的真实验收证据（第 4 步）。"""
    kind = "native_sandbox"

    def prepare(self, scope, probe_dir, params=None, registered=None):
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], detail={"backend": "adapter"},
                         preflight="adapter_managed", manage_proxy_env=False)


class PassthroughGuard:
    """只给测试用（AGENT_BRIDGE_TESTING=1 且 AGENT_BRIDGE_TEST_GUARD=passthrough）：假执行方跑不进真沙箱时，
    让写入流程的其余部分照常测试。不包装命令，回执里标成 test-passthrough。"""
    kind = "test-passthrough"

    def prepare(self, scope, probe_dir, params=None, registered=None):
        return GuardPlan(kind=self.kind, tmp=scope["tmp"], detail={"backend": "none"}, preflight="test")


GUARDS = {g.kind: g for g in (SeatbeltGuard(), NativeSandboxGuard())}


def get_guard(kind, worker=None):
    if kind and os.environ.get("AGENT_BRIDGE_TESTING") == "1" and \
            os.environ.get("AGENT_BRIDGE_TEST_GUARD") == "passthrough":
        return PassthroughGuard()
    guard = GUARDS.get(kind)
    if not guard:
        raise BridgeError("write_guard_unavailable",
                          f"执行方 {worker or '?'} 的写入任务没有可用的系统级写入保护，不派发；只读审核不受影响",
                          worker=worker, write_guard=kind)
    return guard
