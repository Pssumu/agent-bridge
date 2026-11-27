#!/usr/bin/env python3
"""假的 codex CLI，只模拟 agent-bridge 用到的 `codex exec [resume]`。

FAKE_CODEX_MODE: ok | mismatch_hang | orphan | bad_json | schema_invalid | timeout | exit_before_uuid | mismatch | no_complete | fail
                 | second_thread | sandbox_real | blocked | lock_rdir | lock_rundir | unreadable_reply
FAKE_CODEX_LOG:  每次调用追加一行 JSON（argv、stdin），供测试检查参数。
FAKE_CODEX_VERSION: `--version` 的输出（默认 codex-cli 0.172.0）
"""
import json
import os
import sys
import time
import uuid

argv = sys.argv[1:]
if argv == ["--version"]:
    print(os.environ.get("FAKE_CODEX_VERSION", "codex-cli 0.172.0"))
    sys.exit(0)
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
if mode == "sandbox_real":
    # 回放真实 Codex 在嵌套 Seatbelt 里的事件（tests/fixtures，2026-11 实录，已脱敏）：
    # 没有任何 command_execution 事件，命令失败只出现在模型的回复文字里
    fixture = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                           "codex_nested_sandbox_events.jsonl")
    with open(fixture, encoding="utf-8") as fh:
        for line in fh:
            event = json.loads(line)
            if event.get("type") in ("thread.started", "turn.started", "turn.completed"):
                continue   # 这几条由本脚本自己发
            say(event)
reply = {
    "verdict": "blocked" if mode in ("sandbox_real", "blocked") else "needs_changes",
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
    if mode == "lock_rdir":
        os.chmod(os.path.dirname(out), 0o500)   # 轮次目录不可写：回复发布不了
    if mode == "lock_rundir":
        # run 目录不可写（meta.json 写不了），轮次目录仍可写：回复文件能发布，状态提交不了。
        # 先等桥接层存好会话 ID，否则测到的是“会话 ID 存不进去”那条路径
        time.sleep(1)
        os.chmod(os.path.dirname(os.path.dirname(os.path.dirname(out))), 0o500)
    if mode == "unreadable_reply":
        os.chmod(out, 0)   # 桥接层读回复时 EACCES
if mode != "no_complete":
    say({"type": "turn.completed", "usage": {}})
sys.exit(0)
