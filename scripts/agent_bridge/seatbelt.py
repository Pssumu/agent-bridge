"""macOS Seatbelt 写入保护后端：默认拒绝的 profile、命令包装、用本轮实际 profile 做预检。

只放 macOS 细节；通用流程见 write_guard.py（这里只是其中一种后端）。

profile 结构（默认拒绝，参考 Codex 0.172.0 的 Seatbelt 基础策略结构，独立编写）：
- 读：`file-read*` 不限（读不限）。
- 进程：`process-exec`、`process-fork`（子进程、孙进程继承同一策略）；信号和进程查询只限同一沙箱。
- sysctl：只读具名项（CPU 数、页大小、内存、uname 用到的几项）；执行方另需的按观测登记后追加。
- 写：只在写入范围的各个根（project、执行方状态叶子、本轮 tmp）里允许 `file-write*`；`/dev/null` 只允许写数据。
- 网络、mach / IPC、iokit、共享内存：默认全拒；执行方需要的按观测结果逐项传入（第 3、4 步）。

实测（2026-11，macOS 27.2，/usr/bin/sandbox-exec）：上述 profile 下项目外的新建、覆盖、追加、截断、删除、mkdir、
rename（任一端在外）、chmod、utime、xattr、新建指向外部文件的硬链接、经软链接写外部、/tmp、/dev/tty、
子进程和孙进程的越界写入都被拒；/var 与 /private/var 别名按真实路径判断。
**已知限制**：Seatbelt 按路径判断。项目里**事先存在**的、指向项目外文件的硬链接，经项目内路径写入会被放行
（沙箱里新建这种硬链接会被拒）。预检时把项目里链接数大于 1 的普通文件列进提醒。
"""

import os
import subprocess
import sys

from .errors import BridgeError

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SANDBOX_EXEC_EXIT = 71   # sandbox-exec 套不上沙箱时的退出码（EX_OSERR）
SANDBOX_APPLY_FAILED = "sandbox_apply: Operation not permitted"
# 只给测试用：AGENT_BRIDGE_TESTING=1 时才允许把 sandbox-exec 换成假的，避免继承来的变量改变生产行为
TEST_SANDBOX_ENV = "AGENT_BRIDGE_SANDBOX_EXEC"

BASE_SYSCTLS = (
    "hw.ncpu", "hw.activecpu", "hw.logicalcpu", "hw.logicalcpu_max", "hw.physicalcpu", "hw.pagesize",
    "hw.memsize", "hw.machine", "kern.hostname", "kern.osrelease", "kern.osversion", "kern.ostype",
    "kern.version",
)
PROBE_IN = ".agent-bridge-guard-probe"
PROBE_OUT = ".agent-bridge-guard-probe-outside"
HARDLINK_SCAN_LIMIT = 20000   # 预检扫描硬链接时最多看多少个文件（大项目只扫前面这些，提醒里注明）


def sandbox_exec_path():
    if os.environ.get("AGENT_BRIDGE_TESTING") == "1" and os.environ.get(TEST_SANDBOX_ENV):
        return os.environ[TEST_SANDBOX_ENV]
    return SANDBOX_EXEC


def supported():
    """这个平台能不能用 Seatbelt（测试替换了 sandbox-exec 时也算）。"""
    return sys.platform == "darwin" or sandbox_exec_path() != SANDBOX_EXEC


class ProfileError(BridgeError):
    def __init__(self, message, **details):
        super().__init__("write_guard_unavailable", message, **details)


def sbpl_string(text):
    """SBPL 字符串字面量：转义 \\ 和 \"；含控制字符直接拒绝（不尝试转义）。"""
    if not isinstance(text, str) or any(ord(c) < 0x20 or ord(c) == 0x7f for c in text):
        raise ProfileError("写入保护的路径或名字里有控制字符，无法安全写进沙箱策略", value=repr(text)[:200])
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _real_dir(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ProfileError("写入保护的可写目录必须是绝对路径", path=path)
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise ProfileError(f"写入保护的可写目录不存在：{real}", path=real)
    if real == "/":
        raise ProfileError("不能把根目录放进写入范围", path=real)
    return real


def build_profile(write_roots, mach_services=(), sysctls=(), outbound=()):
    """生成默认拒绝的 SBPL profile。

    write_roots：可写目录（会取真实路径；必须已存在）。
    mach_services：允许 mach-lookup 的全局服务名（观测得出，逐项登记）。
    sysctls：在 BASE_SYSCTLS 之外允许读取的 sysctl 名。
    outbound：允许的出站网络，形如 "*:443"（只接受 端口 或 *:端口 / localhost:端口 的写法）。"""
    roots = []
    for root in write_roots:
        real = _real_dir(root)
        if real not in roots:
            roots.append(real)
    if not roots:
        raise ProfileError("写入范围是空的")
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow file-read*)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow signal (target same-sandbox))",
        "(allow process-info* (target same-sandbox))",
        "(allow sysctl-read (sysctl-name " + " ".join(sbpl_string(n) for n in
                                                     dict.fromkeys(BASE_SYSCTLS + tuple(sysctls))) + "))",
        "(allow file-write* " + " ".join(f"(subpath {sbpl_string(r)})" for r in roots) + ")",
        '(allow file-write-data (literal "/dev/null"))',
    ]
    if mach_services:
        lines.append("(allow mach-lookup (global-name " + " ".join(sbpl_string(s) for s in mach_services) + "))")
    for remote in outbound:
        host, _, port = str(remote).rpartition(":")
        if host not in ("*", "localhost") or not port.isdigit() or not (0 < int(port) < 65536):
            raise ProfileError("出站网络只能写成 *:端口 或 localhost:端口", outbound=remote)
        lines.append(f"(allow network-outbound (remote tcp {sbpl_string(remote)}))")
    return "\n".join(lines) + "\n"


def wrap(cmd, profile):
    """在执行方命令前面加上 sandbox-exec（绝对路径）。"""
    return [sandbox_exec_path(), "-p", profile, *cmd]


def preflight(profile, tmp, outside_dir, env=None, timeout=15):
    """用本轮实际的 profile 跑一个最小探针：在本轮 tmp 里写一个文件必须成功，在 outside_dir（范围外）写必须失败。
    返回 None；失败抛 BridgeError：
    - 嵌套沙箱（主窗口本身在 Seatbelt 里）→ sandbox_unavailable；
    - 其他（找不到 sandbox-exec、探针结果不对、超时）→ write_guard_unavailable。"""
    exe = sandbox_exec_path()
    if not supported():
        raise BridgeError("write_guard_unavailable", "这个平台没有 Seatbelt，写入任务无法加上系统级写入保护",
                          platform=sys.platform)
    if not os.path.exists(exe):
        raise BridgeError("write_guard_unavailable", f"找不到 {exe}，写入任务无法加上系统级写入保护", path=exe)
    inside = os.path.join(tmp, PROBE_IN)
    outside = os.path.join(outside_dir, PROBE_OUT)
    for path in (inside, outside):
        if os.path.lexists(path):
            os.unlink(path)
    script = 'printf ok > "$1" || exit 4; if printf x > "$2" 2>/dev/null; then exit 3; fi; exit 0'
    try:
        p = subprocess.run(wrap(["/bin/sh", "-c", script, "sh", inside, outside], profile),
                           capture_output=True, text=True, timeout=timeout, env=env, close_fds=True,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise BridgeError("write_guard_unavailable", "写入保护预检超时", timeout_s=timeout) from None
    except OSError as exc:
        raise BridgeError("write_guard_unavailable", f"写入保护预检无法执行：{exc.strerror or exc}") from None
    stderr = (p.stderr or "").strip()
    try:
        wrote_inside = False
        if os.path.isfile(inside):
            with open(inside, encoding="utf-8") as fh:
                wrote_inside = fh.read() == "ok"
        wrote_outside = os.path.lexists(outside)
    finally:
        for path in (inside, outside):
            if os.path.lexists(path):
                os.unlink(path)
    if p.returncode == SANDBOX_EXEC_EXIT and SANDBOX_APPLY_FAILED in stderr:
        raise BridgeError("sandbox_unavailable",
                          "当前命令跑在系统沙箱里，写入任务的系统级写入保护套不上去（嵌套 sandbox-exec 被拒绝）；"
                          "请让主窗口用不受沙箱限制的方式运行 agent-bridge（例如批准提升权限）",
                          exit_code=p.returncode, stderr=stderr[:300])
    if wrote_outside or p.returncode == 3:
        raise BridgeError("write_guard_unavailable", "写入保护预检失败：沙箱里仍能写写入范围以外的位置，不派发",
                          exit_code=p.returncode)
    if p.returncode != 0 or not wrote_inside:
        raise BridgeError("write_guard_unavailable", "写入保护预检失败：沙箱里写不了本轮临时目录，执行方多半也跑不起来",
                          exit_code=p.returncode, stderr=stderr[:300])
    return None


def hardlinked_files(root, skip_dirs=(), limit=HARDLINK_SCAN_LIMIT):
    """root 里链接数大于 1 的普通文件（相对路径，最多 20 个）和是否扫描完整。
    这类文件可能和项目外的文件是同一个 inode：Seatbelt 按路径判断，经项目内路径写入会改到外面那份。"""
    found, seen, complete = [], 0, True
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for name in filenames:
            seen += 1
            if seen > limit:
                return found, False
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if st.st_nlink > 1 and not os.path.islink(path) and os.path.isfile(path):
                found.append(os.path.relpath(path, root))
                if len(found) >= 20:
                    return found, False   # 只列前 20 个
    return found, complete
