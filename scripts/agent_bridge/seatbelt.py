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
Seatbelt 按路径判断：可写根里**事先存在**的、和根外文件共用 inode 的硬链接，经根内路径写入会改到外面那份
（沙箱里新建这种硬链接会被拒）。所以派发前扫描全部可写根（不跳过任何子目录）：只要有文件的链接没有全部落在
可写根里，或者扫描没能完整做完，就拒绝（write_guard_unavailable）。根内文件之间的硬链接不受影响。
"""

import errno
import os
import secrets
import stat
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
PROBE_PREFIX = ".agent-bridge-guard-"
HARDLINK_SCAN_LIMIT = 300000   # 扫描硬链接时最多看多少个文件；超过就当作确认不了，拒绝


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
    """可写根必须已经是真实路径（调用方登记过的那个），这里不再解析：重新解析可能得到另一个目录。"""
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ProfileError("写入保护的可写目录必须是绝对路径", path=path)
    if path == "/":
        raise ProfileError("不能把根目录放进写入范围", path=path)
    if os.path.realpath(path) != path or not os.path.isdir(path):
        raise ProfileError(f"写入保护的可写目录不是已登记的真实目录（不存在，或路径里有链接）：{path}",
                           path=path, real=os.path.realpath(path))
    return path


def build_profile(write_roots, mach_services=(), sysctls=()):
    """生成默认拒绝的 SBPL profile。

    write_roots：可写目录（必须是已存在的真实路径，原样写进策略）。
    mach_services：允许 mach-lookup 的全局服务名（观测得出，逐项登记）。
    sysctls：在 BASE_SYSCTLS 之外允许读取的 sysctl 名。
    网络：全部拒绝。执行方需要的出站通路在第 3、4 步结合真实执行方另行设计和验收（Seatbelt 只能按端口、
    不能按目标主机限制，单纯放开端口达不到“受控出站”的要求）。"""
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
    return "\n".join(lines) + "\n"


def wrap(cmd, profile):
    """在执行方命令前面加上 sandbox-exec（绝对路径）。"""
    return [sandbox_exec_path(), "-p", profile, *cmd]


# 沙箱里跑的探针：逐个在可写根里独占创建（set -C）一个文件（全部都试，不在第一个失败处停），再试着在范围外写；
# 范围外必须以“Operation not permitted”失败（别的失败原因不能证明是沙箱拦的）。
_PROBE_SCRIPT = r"""
set -C
out=$1; shift
rc=0
for p in "$@"; do printf ok > "$p" 2>/dev/null || rc=4; done
if msg=$( { printf x > "$out"; } 2>&1 ); then exit 3; fi
case "$msg" in *"Operation not permitted"*) exit $rc ;; esac
printf '%s\n' "$msg" >&2
exit 5
"""


def _remove_own(path):
    """只删本次预检建的普通文件（被换成了链接也只删链接本身，不跟随）。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        os.unlink(path)


def preflight(profile, write_roots, outside_dir, env=None, timeout=15):
    """用本轮实际的 profile 跑一个最小探针，证明它真的有效：
    1. 不套沙箱，在 outside_dir（范围外、桥接层自己的目录）独占创建再删除一个文件，证明那里本来可写；
    2. 套沙箱：每个可写根里都能独占创建一个文件；范围外写入必须以 EPERM 失败。
    探针文件名每次随机、独占创建，结束（含超时、异常）时只清理本次建的。
    失败抛 BridgeError：嵌套沙箱 → sandbox_unavailable；其他 → write_guard_unavailable。"""
    exe = sandbox_exec_path()
    if not supported():
        raise BridgeError("write_guard_unavailable", "这个平台没有 Seatbelt，写入任务无法加上系统级写入保护",
                          platform=sys.platform)
    if not os.path.exists(exe):
        raise BridgeError("write_guard_unavailable", f"找不到 {exe}，写入任务无法加上系统级写入保护", path=exe)
    tag = secrets.token_hex(8)
    inside = [os.path.join(root, f"{PROBE_PREFIX}{tag}") for root in dict.fromkeys(write_roots)]
    outside = os.path.join(outside_dir, f"{PROBE_PREFIX}{tag}-outside")
    try:
        try:
            fd = os.open(outside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            os.unlink(outside)
        except OSError as exc:
            raise BridgeError("write_guard_unavailable", "范围外的探针位置本来就写不了，预检证明不了隔离有效",
                              path=outside, detail=exc.strerror) from None
        try:
            p = subprocess.run(wrap(["/bin/sh", "-c", _PROBE_SCRIPT, "sh", outside, *inside], profile),
                               capture_output=True, text=True, timeout=timeout, env=env, close_fds=True,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise BridgeError("write_guard_unavailable", "写入保护预检超时", timeout_s=timeout) from None
        except OSError as exc:
            raise BridgeError("write_guard_unavailable", f"写入保护预检无法执行：{exc.strerror or exc}") from None
        stderr = (p.stderr or "").strip()
        if p.returncode == SANDBOX_EXEC_EXIT and SANDBOX_APPLY_FAILED in stderr:
            raise BridgeError("sandbox_unavailable",
                              "当前命令跑在系统沙箱里，写入任务的系统级写入保护套不上去（嵌套 sandbox-exec 被拒绝）；"
                              "请让主窗口用不受沙箱限制的方式运行 agent-bridge（例如批准提升权限）",
                              exit_code=p.returncode, stderr=stderr[:300])
        if os.path.lexists(outside) or p.returncode == 3:
            raise BridgeError("write_guard_unavailable", "写入保护预检失败：沙箱里仍能写写入范围以外的位置，不派发",
                              exit_code=p.returncode)
        missing = [path for path in inside if not _wrote_ok(path)]
        if p.returncode != 0 or missing:
            raise BridgeError("write_guard_unavailable",
                              "写入保护预检失败：沙箱里写不了某个可写目录，或范围外的写入不是被沙箱拒绝的",
                              exit_code=p.returncode, stderr=stderr[:300],
                              unwritable=[os.path.dirname(m) for m in missing])
        return None
    finally:
        for path in (*inside, outside):
            _remove_own(path)


def _wrote_ok(path):
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return False
        with open(path, encoding="utf-8") as fh:
            return fh.read() == "ok"
    except OSError:
        return False


def external_hardlinks(write_roots, limit=HARDLINK_SCAN_LIMIT):
    """扫描全部可写根（不跳过任何子目录、不跟随目录链接），找出链接没有全部落在可写根里的普通文件。
    返回 (路径列表（最多 20 个）, 是否完整扫描)。扫描出错、超过上限 → 不完整（调用方应当拒绝）。"""
    seen = {}       # (dev, ino) → [nlink, 在根里看到的次数, 第一个路径]
    count = 0
    errors = []
    for root in dict.fromkeys(write_roots):
        for dirpath, _dirnames, filenames in os.walk(root, onerror=errors.append):
            for name in filenames:
                count += 1
                if count > limit:
                    return [], False
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError as exc:
                    if exc.errno != errno.ENOENT:   # 扫描时刚被删掉的不算
                        errors.append(exc)
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    entry = seen.setdefault((st.st_dev, st.st_ino), [st.st_nlink, 0, path])
                    entry[1] += 1
    if errors:
        return [], False
    external = [entry[2] for entry in seen.values() if entry[1] < entry[0]]
    return external[:20], True
