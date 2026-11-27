"""文件工具：原子写入、文件锁、时间。仅支持 macOS / Linux（fcntl）。"""

import contextlib
import datetime
import fcntl
import json
import os
import tempfile

from .errors import LockBusy, StorageError, storage_error


def now():
    return datetime.datetime.now().astimezone()


def now_iso():
    return now().isoformat(timespec="seconds")


def parse_iso(text):
    try:
        return datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def atomic_write_text(path, text):
    """原子写入。权限或 I/O 错误转成 StorageError（data_dir_unwritable / data_io_failed），不抛 traceback。"""
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    except OSError as exc:
        raise storage_error(exc, directory, "write") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        if isinstance(exc, OSError):
            raise storage_error(exc, path, "write") from None
        raise


def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except OSError as exc:
        raise storage_error(exc, path, "read") from None
    except ValueError as exc:   # JSON 损坏（含编码错误）
        raise StorageError("data_corrupt", f"文件内容损坏，不是合法 JSON：{path}", path=path,
                           operation="read", detail=str(exc)[:200]) from None


@contextlib.contextmanager
def file_lock(path, blocking=True):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise storage_error(exc, path, "lock") from None
    try:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError:
            raise LockBusy(path) from None
        except OSError as exc:   # 非竞争类错误（如文件系统不支持锁）不能当成“忙”
            raise storage_error(exc, path, "lock") from None
        try:
            yield
        finally:
            # 解锁失败不能盖住已经提交的数据或已经发出的回执：关闭 fd 本身就会释放 flock
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def makedirs(path, operation="mkdir"):
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise storage_error(exc, path, operation) from None


def probe_writable(directory):
    """确认能在目录里建文件（独占创建、只删自己的）。用于派发前和 setup 写配置前。"""
    makedirs(directory, "probe")
    try:
        fd, probe = tempfile.mkstemp(dir=directory, prefix=".probe-")
        os.close(fd)
        os.unlink(probe)
    except OSError as exc:
        raise storage_error(exc, directory, "probe") from None


def expand(path, base=None):
    path = os.path.expanduser(os.path.expandvars(path))
    if not os.path.isabs(path):
        path = os.path.join(base or os.getcwd(), path)
    return os.path.abspath(path)
