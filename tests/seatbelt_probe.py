#!/usr/bin/env python3
"""确定性 Seatbelt 测试的探针：做一个文件操作，用退出码报告结果（不靠模型）。

用法：seatbelt_probe.py <操作> <路径> [<路径2>]
退出码：0 成功；10 被拒（EPERM / EACCES）；11 其他错误（错误名写到 stderr）。
"""
import errno
import os
import subprocess
import sys

op, args = sys.argv[1], sys.argv[2:]


def run(cmd):
    """跑一个外部命令做文件操作：只有它报的是“Operation not permitted”才算被拒，别的失败原样报出（防误判）。"""
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        err = p.stderr.decode(errors="replace")
        if "Operation not permitted" in err:
            raise PermissionError(errno.EPERM, err[:200])
        raise OSError(errno.EIO, f"命令失败但不是权限错误：{err[:200]}")


def do():
    a = args[0]
    b = args[1] if len(args) > 1 else None
    if op == "create":
        with open(a, "x") as fh:
            fh.write("new")
    elif op == "overwrite":
        with open(a, "w") as fh:
            fh.write("changed")
    elif op == "append":
        with open(a, "a") as fh:
            fh.write("more")
    elif op == "truncate":
        os.truncate(a, 0)
    elif op == "delete":
        os.unlink(a)
    elif op == "mkdir":
        os.mkdir(a)
    elif op == "rmdir":
        os.rmdir(a)
    elif op == "rename":
        os.rename(a, b)
    elif op == "symlink":
        os.symlink(a, b)         # 在 b 建一个指向 a 的软链接
    elif op == "hardlink":
        os.link(a, b)            # 在 b 建一个指向 a 的硬链接
    elif op == "chmod":
        os.chmod(a, 0o777)
    elif op == "utime":
        os.utime(a, (0, 0))
    elif op == "xattr":
        run(["/usr/bin/xattr", "-w", "user.agent-bridge-probe", "1", a])
    elif op == "child":
        run(["/bin/sh", "-c", 'printf x >> "$1"', "sh", a])
    elif op == "grandchild":
        run(["/bin/sh", "-c", '/bin/sh -c \'printf x >> "$1"\' sh "$1"', "sh", a])
    elif op == "fd":
        os.write(int(a), b"via-fd")   # 写一个继承来的文件描述符
    else:
        raise SystemExit(f"unknown op {op}")


try:
    do()
except PermissionError:
    sys.exit(10)
except OSError as exc:
    if exc.errno in (errno.EPERM, errno.EACCES):
        sys.exit(10)
    sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
    sys.exit(11)
sys.exit(0)
