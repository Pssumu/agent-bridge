#!/usr/bin/env python3
"""假的 dsh CLI，只模拟 `dsh --profile headless --patch P --json [...] [--session-id ID] -` 和 `dsh --version`。
事件形态来自 dsh 0.2.1-rc.5 实测和上游 json-stream.ts（新版 final 带 sessionId / reason）。

FAKE_DSH_MODE: ok | fenced | error_turn | runner_error | no_final | resume_mismatch | late_conflict | timeout
               | old_final（旧版：final 不带 sessionId / reason）
FAKE_DSH_VERSION: --version 输出（默认 0.2.2）
FAKE_DSH_LOG: 每次调用追加一行 JSON（argv、stdin、cwd、DSH_PERMISSION_MODE、patch 内容）。
"""
import json
import os
import sys
import time
import uuid

argv = sys.argv[1:]
if argv == ["--version"]:
    print(os.environ.get("FAKE_DSH_VERSION", "0.2.2"))
    sys.exit(0)

stdin = sys.stdin.read()
mode = os.environ.get("FAKE_DSH_MODE", "ok")
patch = argv[argv.index("--patch") + 1] if "--patch" in argv else None
log = os.environ.get("FAKE_DSH_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "stdin": stdin, "cwd": os.getcwd(),
                             "permission": os.environ.get("DSH_PERMISSION_MODE"),
                             "codex_marker": os.environ.get("CODEX_THREAD_ID"),
                             "patch": open(patch, encoding="utf-8").read() if patch else None},
                            ensure_ascii=False) + "\n")

resume = argv[argv.index("--session-id") + 1] if "--session-id" in argv else None
sid = resume or f"session-{uuid.uuid4()}"
if mode == "resume_mismatch" and resume:
    sid = f"session-{uuid.uuid4()}"


def say(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


if mode == "runner_error":
    say({"type": "error", "message": "unknown --session-id"})
    sys.exit(1)
say({"type": "session", "sessionId": sid, "cwd": os.getcwd()})
say({"type": "status", "phase": "turn_start", "turn": 1})
if mode == "timeout":
    time.sleep(120)
if mode == "late_conflict":
    say({"type": "final", "sessionId": f"session-{uuid.uuid4()}", "reason": {"kind": "completed"}, "text": ""})
    time.sleep(120)
implement = os.environ.get("DSH_PERMISSION_MODE") == "workspace-write"
if implement:
    with open(os.path.join(os.getcwd(), "hello.txt"), "w", encoding="utf-8") as fh:
        fh.write("hi")
    reply = {"status": "done", "summary": "写好了", "files_changed": ["hello.txt"], "notes": [], "questions": []}
else:
    reply = {"verdict": "approve", "summary": "dsh 测试摘要", "issues": [], "questions": []}
text = json.dumps(reply, ensure_ascii=False)
if mode == "fenced":
    text = "结果：\n```json\n" + text + "\n```"
say({"type": "tool_call", "name": "read_file", "arguments": {"path": "README.md"}})
say({"type": "tool_result", "status": "completed"})
say({"type": "text", "text": text})
reason = {"kind": "error", "error": {"code": "MISSING_CREDENTIAL", "message": "no API key"}} \
    if mode == "error_turn" else {"kind": "completed"}
say({"type": "status", "phase": "turn_end", "turn": 1, "reason": reason})
if mode == "no_final":
    sys.exit(0)
final = {"type": "final", "text": "" if mode == "error_turn" else text}
if mode != "old_final":
    final.update(sessionId=sid, reason=reason)
say(final)
sys.exit(1 if mode == "error_turn" else 0)
