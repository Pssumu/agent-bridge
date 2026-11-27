#!/usr/bin/env python3
"""假的 codex CLI，只模拟 agent-bridge 用到的 `codex exec [resume]`。

FAKE_CODEX_MODE: ok | mismatch_hang | orphan | bad_json | schema_invalid | timeout | exit_before_uuid | mismatch | no_complete | fail
                 | second_thread
FAKE_CODEX_LOG:  每次调用追加一行 JSON（argv、stdin），供测试检查参数。
"""
import json
import os
import sys
import time
import uuid

argv = sys.argv[1:]
stdin = sys.stdin.read()
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
log = os.environ.get("FAKE_CODEX_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "stdin": stdin, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")


def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None


out = opt("-o")
is_resume = "resume" in argv
sid = argv[-2] if is_resume else str(uuid.uuid4())


def say(obj):
    print(json.dumps(obj), flush=True)


if mode == "exit_before_uuid":
    sys.exit(1)
if mode in ("mismatch", "mismatch_hang") and is_resume:
    sid = str(uuid.uuid4())
say({"type": "thread.started", "thread_id": sid})
if mode == "second_thread":
    say({"type": "thread.started", "thread_id": str(uuid.uuid4())})
    time.sleep(120)   # 桥接层应立即停止
say({"type": "turn.started"})
if mode == "orphan":
    # 留下一个忽略 SIGTERM、继承 stdout 的子进程，然后自己也挂起
    import subprocess
    child = subprocess.Popen([sys.executable, "-c",
                              "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(120)"])
    with open(os.environ["FAKE_CODEX_CHILD"], "w") as fh:
        fh.write(str(child.pid))
    time.sleep(120)
if mode == "timeout" or (mode == "mismatch_hang" and is_resume):
    time.sleep(120)
if mode == "fail":
    say({"type": "turn.failed", "error": {"message": "model error"}})
    sys.exit(1)
reply = {
    "verdict": "needs_changes",
    "summary": "测试摘要",
    "issues": [{"severity": "high", "location": "plan.md:1", "problem": "问题", "suggestion": "建议"}],
    "questions": ["要确认吗？"],
}
if out:
    with open(out, "w", encoding="utf-8") as fh:
        if mode == "bad_json":
            fh.write("not json")
        elif mode == "schema_invalid":
            json.dump({"verdict": "maybe"}, fh)
        else:
            json.dump(reply, fh, ensure_ascii=False)
if mode != "no_complete":
    say({"type": "turn.completed", "usage": {}})
sys.exit(0)
