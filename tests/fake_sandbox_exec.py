#!/usr/bin/env python3
"""假的 sandbox-exec：测试里替换 /usr/bin/sandbox-exec，让沙箱预检与运行环境无关。

FAKE_SANDBOX_MODE: ok（默认，退出 0）| nested_denied（模拟主窗口已在 Seatbelt 里：退出 71）
                   | other_fail（原因不明的失败：退出 1）
"""
import os
import sys

if os.environ.get("FAKE_SANDBOX_MODE", "ok") == "nested_denied":
    sys.stderr.write("sandbox-exec: sandbox_apply: Operation not permitted\n")
    sys.exit(71)
if os.environ.get("FAKE_SANDBOX_MODE") == "other_fail":
    sys.stderr.write("something else went wrong\n")
    sys.exit(1)
sys.exit(0)
