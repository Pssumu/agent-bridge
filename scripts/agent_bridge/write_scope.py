"""写入任务的写入范围（write scope）：用户批准的唯一可写目录 + 执行方状态目录 + 本轮私有临时目录。

- project：`--project`，0.5.0 只支持一个。登记规范路径（realpath；macOS 上再用 F_GETPATH 取得
  文件系统里的真实大小写）和目录身份（设备号 + inode）。续接时复核：路径或身份变了 → 范围已变，要新开 run。
- 不允许当 project 的目录：根目录、主目录及其祖先、数据目录本身、包含数据目录的目录、数据目录里的目录。
  比较一律按目录身份做，不按字符串：大小写别名（/users/x）、/var 与 /private/var 之类的别名都绕不过。
  macOS 的系统数据卷经 firmlink 挂在 /System/Volumes/Data 下（/Users 与 /System/Volumes/Data/Users 是同一目录），
  祖先链按两种写法都算，/System/Volumes/Data 这类“包含主目录”的目录同样拒绝。
- state：执行方自身必需的状态叶子目录（按执行方 + 版本登记，第 3、4 步才有内容）。
- tmp：本轮私有临时目录 <run>/rounds/NN/tmp（0700）。
"""

import os
import stat
import sys

from .errors import BridgeError, NeedsUser, StorageError
from .fsutil import storage_error

TMP_NAME = "tmp"
DATA_VOLUME = "/System/Volumes/Data"   # macOS 系统数据卷的挂载点（firmlink）


def canonical(path):
    """规范路径：realpath；macOS 上再取文件系统记录的真实路径（修正大小写）。取不到就退回 realpath。"""
    real = os.path.realpath(os.path.expanduser(path))
    if sys.platform == "darwin" and os.path.isdir(real):
        try:
            import fcntl
            # 只按目录打开、不阻塞：路径在检查后被换成 FIFO 等也不会卡住
            fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
        except (ImportError, OSError):
            return real
        try:
            buf = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            got = buf.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            if got and os.path.isabs(got):
                return got
        except (AttributeError, OSError, ValueError):
            pass
        finally:
            os.close(fd)
    return real


def dir_identity(path):
    st = os.stat(path)
    return st.st_dev, st.st_ino


def _ancestors(path):
    """path 及其所有祖先目录（含 /）。"""
    out = []
    cur = path
    while True:
        out.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            return out
        cur = parent


def _aliases(path):
    """path 的等价写法：macOS 上加上（或去掉）系统数据卷前缀。只有两种写法确实是同一个目录
    （设备号 + inode 相同）才算别名：/System/Library 这类两边各有一份的同名目录不算。"""
    out = [path]
    if sys.platform != "darwin":
        return out
    if path == DATA_VOLUME or path.startswith(DATA_VOLUME + "/"):
        alt = path[len(DATA_VOLUME):] or "/"
    else:
        alt = DATA_VOLUME + path
    try:
        if dir_identity(alt) == dir_identity(path):
            out.append(alt)
    except OSError:
        pass
    return out


def _chain_identities(path):
    """path 的所有等价写法及其祖先目录的身份。"""
    found = set()
    for alias in _aliases(path):
        found |= _identities(_ancestors(alias))
    return found


def _identities(paths):
    found = set()
    for p in paths:
        try:
            found.add(dir_identity(p))
        except OSError:
            continue
    return found


def _has_control_chars(text):
    return any(ord(c) < 0x20 or ord(c) == 0x7f for c in text)


def _home_dirs():
    homes = [os.path.expanduser("~")]
    try:
        import pwd
        homes.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        pass
    return [h for h in dict.fromkeys(homes) if h]


def check_project(path, data_dir):
    """校验写入任务的 project，返回 {"path", "dev", "ino"}。不合格抛 BridgeError（未派发）。"""
    raw = os.path.expanduser(path)
    if _has_control_chars(raw):
        raise BridgeError("project_not_allowed", "可写目录的路径里有控制字符，不能作为写入任务的 --project",
                          project_dir=raw)
    if not os.path.isdir(os.path.realpath(raw)):
        raise BridgeError("project_missing", f"项目目录不存在或不是目录：{os.path.realpath(raw)}")
    real = canonical(raw)
    if _has_control_chars(real):
        raise BridgeError("project_not_allowed", "可写目录的真实路径里有控制字符，不能作为写入任务的 --project",
                          project_dir=real)
    try:
        ident = dir_identity(real)
    except OSError as exc:
        raise BridgeError("project_missing", f"读不到项目目录：{real}（{exc.strerror}）") from None

    def refuse(why):
        raise BridgeError("project_not_allowed", f"{why}，不能作为写入任务的可写目录：{real}；"
                          "请让用户指定一个具体的项目目录", project_dir=real)

    # 进程的 HOME 和系统账户登记的主目录都保护（启动环境可能改了 HOME）；规范大小写后再生成别名
    if any(ident in _chain_identities(canonical(home)) for home in _home_dirs()):
        refuse("这是根目录、主目录或主目录的上级目录")
    data_real = canonical(data_dir)
    if ident in _chain_identities(data_real):
        refuse("这是数据目录本身或包含数据目录的目录")
    try:
        data_ident = dir_identity(data_real)
    except OSError:
        data_ident = None
    # 项目在数据目录里：项目的每种等价写法的上级目录里有数据目录（嵌套 firmlink 也算）
    if data_ident and any(data_ident in _identities(_ancestors(alias)[1:]) for alias in _aliases(real)):
        refuse("这个目录在数据目录里面")
    return {"path": real, "dev": ident[0], "ino": ident[1]}


def same_dir(a, b):
    """两个路径是不是同一个目录（按目录身份）。任何一个读不到 → False。"""
    try:
        return dir_identity(os.path.realpath(os.path.expanduser(a))) == dir_identity(os.path.realpath(b))
    except OSError:
        return False


def verify_project(registered, data_dir):
    """续接或派发登记前复核：目录规则仍然满足，规范路径和目录身份都没变。变了 → write_scope_changed。"""
    path = registered.get("path")
    try:
        current = check_project(path, data_dir)
    except BridgeError as exc:
        raise NeedsUser("write_scope_changed",
                        "这个写入任务登记的可写目录已经不可用或不再允许写入；不能沿用原来的批准范围。"
                        "请和用户确认后新开（send --new）", run_project=path, reason=exc.code,
                        detail=exc.message) from None
    if (current["path"], current["dev"], current["ino"]) != (path, registered.get("dev"), registered.get("ino")):
        raise NeedsUser("write_scope_changed",
                        "这个写入任务登记的可写目录已经变了（被改名、移动或替换成另一个目录）；"
                        "不能沿用原来的批准范围。请和用户确认后新开（send --new）",
                        run_project=path, current_project=current["path"],
                        registered={"dev": registered.get("dev"), "ino": registered.get("ino")},
                        current={"dev": current["dev"], "ino": current["ino"]})
    return current


def check_inside(path, run_dir):
    """确认 path（可以还不存在）真的在 run_dir 下面：路径上已存在的各级（如 rounds/）没有被链接到别处。
    返回真实路径。"""
    expected = os.path.join(os.path.realpath(run_dir), os.path.relpath(path, run_dir))
    if os.path.realpath(path) != expected:
        raise StorageError("data_corrupt", f"本轮目录不在 run 目录里（被换成了指向别处的链接）：{path}",
                           path=path, real=os.path.realpath(path), operation="round_dir")
    return expected


def make_round_tmp(rdir, run_dir):
    """本轮私有临时目录：以 0700 独占创建。已存在时只接受本用户拥有的真实目录（不跟随符号链接），再收紧权限。
    轮次目录必须真的在这个 run 的目录下面：rounds/ 或 rounds/NN 被换成指向别处的链接时拒绝。"""
    expected = check_inside(rdir, run_dir)
    path = os.path.join(expected, TMP_NAME)   # 真实路径：系统沙箱按真实路径匹配
    try:
        try:
            os.mkdir(path, 0o700)
            return path
        except FileExistsError:
            st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise StorageError("data_corrupt", f"本轮临时目录的位置被别的东西占了（不是本用户的真实目录）：{path}",
                               path=path, operation="mkdir_tmp")
        os.chmod(path, 0o700)   # 上面已确认是真实目录（lstat），chmod 不会落到链接目标上
    except OSError as exc:
        raise storage_error(exc, path, "mkdir_tmp") from None
    return path


def round_scope(registered, tmp, state=()):
    """本轮实际放行的写入范围（记进 meta 的这一轮和 accepted 回执）。"""
    return {"project": registered["path"], "state": list(state), "tmp": tmp}
