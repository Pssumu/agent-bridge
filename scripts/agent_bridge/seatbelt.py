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
import json
import os
import re
import secrets
import socket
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
PROBE_PREFIX = ".agent-bridge-guard-"   # 预检的探针目录名前缀（后接随机值）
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


_REGEX_META = re.compile(r"([.\[\]()*+?{}^$|\\])")


def regex_path(path):
    """把路径放进 SBPL 正则（#"..."）：转义正则元字符；含双引号或控制字符的路径直接拒绝（不尝试转义）。"""
    if not isinstance(path, str) or '"' in path or any(ord(c) < 0x20 or ord(c) == 0x7f for c in path):
        raise ProfileError("要保护的路径里有双引号或控制字符，无法安全写进沙箱策略", value=repr(path)[:200])
    return _REGEX_META.sub(r"\\\1", path)


def build_profile(write_roots, mach_services=(), sysctls=(), proxy_port=None, deny_regexes=(), deny_subpaths=()):
    """生成默认拒绝的 SBPL profile。

    write_roots：可写目录（必须是已存在的真实路径，原样写进策略）。
    mach_services：允许 mach-lookup 的全局服务名（观测得出，逐项登记）。
    sysctls：在 BASE_SYSCTLS 之外允许读取的 sysctl 名。
    deny_regexes / deny_subpaths：写在放行规则之后、优先生效的拒绝写入规则（例如项目里所有层级的 .git
    和 hooks 目录）。实测（macOS 27.2）后写的 deny 会盖过前面对整个项目的 allow。
    proxy_port：桥接层出站代理（egress_proxy.py）在 127.0.0.1 上的端口。给了就只放行连这一个本机端口；
    其余网络（外网、其他本机端口、Unix socket、DNS）一律拒绝——Seatbelt 只能按端口、不能按目标主机限制，
    所以“只能到达模型 API”由出站代理按主机名把关。"""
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
    for pattern in deny_regexes:
        if '"' in pattern or any(ord(c) < 0x20 or ord(c) == 0x7f for c in pattern):
            raise ProfileError("拒绝规则里有双引号或控制字符", value=repr(pattern)[:200])
        lines.append(f'(deny file-write* (regex #"{pattern}"))')
    for path in deny_subpaths:
        lines.append(f"(deny file-write* (subpath {sbpl_string(path)}))")
    if proxy_port is not None:
        if isinstance(proxy_port, bool) or not isinstance(proxy_port, int) or not 0 < proxy_port < 65536:
            raise ProfileError("出站代理端口不对", port=proxy_port)
        # tcp4：只放行 IPv4 TCP（实测 `remote ip` 会连同一端口的 IPv6 和 UDP 一起放行）
        lines.append(f'(allow network-outbound (remote tcp4 "localhost:{proxy_port}"))')
    return "\n".join(lines) + "\n"


def wrap(cmd, profile):
    """在执行方命令前面加上 sandbox-exec（绝对路径）。"""
    return [sandbox_exec_path(), "-p", profile, *cmd]


# 沙箱里跑的探针（Python，直接报告每次写入的数字 errno，不靠解析错误文字）：
# 逐个在可写根里独占创建一个文件（全部都试），再试着在范围外独占创建；输出 JSON {"inside": [...], "outside": ...}，
# 成功记 0，失败记 errno。
_PROBE_CODE = r"""
import json, os, socket, sys
def attempt(path):
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        return 0
    except OSError as exc:
        return exc.errno or -1
def dial(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect((host, port))
        return 0
    except OSError as exc:
        return exc.errno or -1
    finally:
        s.close()
spec = json.loads(sys.argv[1])
out = {"inside": [attempt(p) for p in spec["inside"]], "outside": attempt(spec["outside"]),
       "decoy": dial("127.0.0.1", spec["decoy"]), "external": dial(*spec["external"])}
if spec.get("proxy"):
    out["proxy"] = dial("127.0.0.1", spec["proxy"])
print(json.dumps(out))
"""
EXTERNAL_PROBE = ("1.1.1.1", 443)   # 沙箱里连它必须以 EPERM 失败（被沙箱拦，不是网络不通）


class _ProbeDirs:
    """预检的探针命名空间：父进程在每个位置独占创建一个随机名的私有目录，探针只在这些目录里建文件。
    目录是本次建的，里面的东西也就都是本次的；结束时（含超时、输出丢失、异常）核对目录身份没变，
    只删目录里的普通文件和链接（不跟随），再删目录。身份变了（被换掉）就不动。"""

    def __init__(self, locations):
        self.dirs = []   # [(path, (dev, ino))]
        for _ in range(5):
            tag = secrets.token_hex(8)
            paths = [os.path.join(loc, f"{PROBE_PREFIX}{tag}") for loc in locations]
            if not any(os.path.lexists(path) for path in paths):
                break
        else:
            raise BridgeError("write_guard_unavailable", "找不到不冲突的探针目录名，预检无法进行")
        try:
            for path in paths:
                os.mkdir(path, 0o700)
                st = os.lstat(path)
                self.dirs.append((path, (st.st_dev, st.st_ino)))
        except OSError as exc:
            self.cleanup()
            raise BridgeError("write_guard_unavailable", f"预检建不了探针目录：{exc.filename}（{exc.strerror}）",
                              path=exc.filename) from None

    def file(self, index):
        return os.path.join(self.dirs[index][0], "probe")

    def cleanup(self):
        for path, ident in self.dirs:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != ident:
                continue   # 被换掉了：不是本次建的，不动
            try:
                for name in os.listdir(path):
                    child = os.path.join(path, name)
                    if stat.S_ISREG(os.lstat(child).st_mode) or stat.S_ISLNK(os.lstat(child).st_mode):
                        os.unlink(child)
                os.rmdir(path)
            except OSError:
                pass   # 尽力清理：留下的只是本次建的空目录或探针文件


def unique_roots(write_roots):
    """按目录身份去重（大小写别名等指向同一目录的只留第一个）。读不到的原样保留，交给后续检查报错。"""
    out, seen = [], set()
    for root in write_roots:
        try:
            st = os.stat(root)
            key = (st.st_dev, st.st_ino)
        except OSError:
            key = ("path", root)
        if key not in seen:
            seen.add(key)
            out.append(root)
    return out


def _errno_value(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def preflight(profile, write_roots, outside_dir, env=None, timeout=15, proxy_port=None):
    """用本轮实际的 profile 跑一个最小探针，证明它真的有效：
    1. 在每个可写根和 outside_dir（范围外、桥接层自己的目录）里各独占创建一个私有探针目录；
       不套沙箱时在范围外的探针目录里建再删一个文件，证明那里本来可写；
    2. 套沙箱：每个可写根的探针目录里都能独占创建文件；范围外的独占创建必须以 EPERM 失败（数字 errno）；
       探针进程必须正常退出（退出码 0），结果的类型和长度严格校验；
    3. 网络：沙箱里连外网（EXTERNAL_PROBE）和本机另一个端口（预检临时开的诱饵端口）都必须以 EPERM 失败；
       给了 proxy_port 时，连出站代理端口必须成功。
    失败抛 BridgeError：嵌套沙箱 → sandbox_unavailable；其他 → write_guard_unavailable。"""
    exe = sandbox_exec_path()
    if not supported():
        raise BridgeError("write_guard_unavailable", "这个平台没有 Seatbelt，写入任务无法加上系统级写入保护",
                          platform=sys.platform)
    if not os.path.exists(exe):
        raise BridgeError("write_guard_unavailable", f"找不到 {exe}，写入任务无法加上系统级写入保护", path=exe)
    roots = unique_roots(write_roots)
    probes = _ProbeDirs([*roots, outside_dir])
    decoy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            decoy.bind(("127.0.0.1", 0))
            decoy.listen(4)
            decoy_port = decoy.getsockname()[1]
        except OSError:
            decoy_port = None   # 开不了诱饵端口（多半主窗口本身在沙箱里）：先让下面判断嵌套沙箱，再拒绝
        inside = [probes.file(n) for n in range(len(roots))]
        outside = probes.file(len(roots))
        try:
            os.close(os.open(outside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
            os.unlink(outside)
        except OSError as exc:
            raise BridgeError("write_guard_unavailable", "范围外的探针位置本来就写不了，预检证明不了隔离有效",
                              path=outside, detail=exc.strerror) from None
        try:
            spec = {"inside": inside, "outside": outside, "decoy": decoy_port or 9,
                    "external": list(EXTERNAL_PROBE), "proxy": proxy_port}
            p = subprocess.run(wrap([sys.executable, "-I", "-S", "-B", "-c", _PROBE_CODE, json.dumps(spec)], profile),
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
        if os.path.lexists(outside):
            raise BridgeError("write_guard_unavailable", "写入保护预检失败：沙箱里仍能写写入范围以外的位置，不派发")
        if decoy_port is None:
            raise BridgeError("write_guard_unavailable", "预检开不了本机诱饵端口，证明不了沙箱拦住了本机其他端口")
        try:
            result = json.loads((p.stdout or "").strip().splitlines()[-1])
            codes, out_code = result["inside"], result["outside"]
            net = {k: result[k] for k in ("decoy", "external")}
            if proxy_port is not None:
                net["proxy"] = result["proxy"]
        except (ValueError, IndexError, KeyError, TypeError):
            codes, out_code, net = None, None, {}
        if p.returncode != 0 or not isinstance(codes, list) or len(codes) != len(inside) \
                or not all(_errno_value(c) for c in codes) or not _errno_value(out_code) \
                or not net or not all(_errno_value(v) for v in net.values()):
            raise BridgeError("write_guard_unavailable", "写入保护预检没有给出有效结果（探针没能在沙箱里正常运行）",
                              exit_code=p.returncode, stderr=stderr[:300])
        if out_code == 0:
            raise BridgeError("write_guard_unavailable", "写入保护预检失败：沙箱里仍能写写入范围以外的位置，不派发")
        unwritable = [roots[n] for n, code in enumerate(codes) if code != 0]
        if unwritable or out_code != errno.EPERM:
            raise BridgeError("write_guard_unavailable",
                              "写入保护预检失败：沙箱里写不了某个可写目录，或范围外的写入不是被沙箱拒绝的（errno 不是 EPERM）",
                              unwritable=unwritable, outside_errno=out_code)
        if net["decoy"] != errno.EPERM or net["external"] != errno.EPERM:
            raise BridgeError("write_guard_unavailable",
                              "写入保护预检失败：沙箱里的网络没有被拦住（外网或本机其他端口没有以 EPERM 失败），不派发",
                              decoy_errno=net["decoy"], external_errno=net["external"])
        if proxy_port is not None and net["proxy"] != 0:
            raise BridgeError("write_guard_unavailable", "写入保护预检失败：沙箱里连不上出站代理，执行方会连不上模型 API",
                              proxy_errno=net["proxy"])
        return None
    finally:
        decoy.close()
        probes.cleanup()


def external_hardlinks(write_roots, limit=HARDLINK_SCAN_LIMIT):
    """扫描全部可写根（不跳过任何子目录、不跟随目录链接），找出链接没有全部落在可写根里的普通文件。
    返回 (路径列表（最多 20 个）, 是否完整扫描)。扫描出错、超过上限 → 不完整（调用方应当拒绝）。"""
    seen = {}       # (dev, ino) → [nlink, 在根里看到的次数, 第一个路径]
    entries = set()  # 已经数过的目录项（父目录身份 + 名字）：根互相包含或是别名时不重复计数
    count = 0
    errors = []
    for root in dict.fromkeys(write_roots):
        for dirpath, _dirnames, filenames in os.walk(root, onerror=errors.append):
            try:
                parent = os.stat(dirpath)
            except OSError as exc:
                errors.append(exc)
                continue
            for name in filenames:
                entry_key = (parent.st_dev, parent.st_ino, name)
                if entry_key in entries:
                    continue
                entries.add(entry_key)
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
                    if entry[0] != st.st_nlink:
                        return [], False   # 扫描期间链接数变了：结果不可信
                    entry[1] += 1
    if errors:
        return [], False
    external = [entry[2] for entry in seen.values() if entry[1] < entry[0]]
    return external[:20], True
