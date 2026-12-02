"""路径小工具（只读审核仍要用的那部分；0.6.1 之前在 write_scope.py 里，写入任务移除后只留这两个）。"""

import os

from .errors import StorageError


def same_dir(a, b):
    """两个路径是不是同一个目录（按目录身份，大小写别名、/var 与 /private/var 之类的写法都算）。任何一个读不到 → False。"""
    try:
        sa = os.stat(os.path.realpath(os.path.expanduser(a)))
        sb = os.stat(os.path.realpath(b))
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def check_inside(path, run_dir):
    """确认 path（可以还不存在）真的在 run_dir 下面：路径上已存在的各级（如 rounds/）没有被链接到别处。
    返回真实路径。"""
    expected = os.path.join(os.path.realpath(run_dir), os.path.relpath(path, run_dir))
    if os.path.realpath(path) != expected:
        raise StorageError("data_corrupt", f"本轮目录不在 run 目录里（被换成了指向别处的链接）：{path}",
                           path=path, real=os.path.realpath(path), operation="round_dir")
    return expected
