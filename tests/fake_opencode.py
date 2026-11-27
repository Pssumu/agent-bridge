#!/usr/bin/env python3
"""假的 opencode CLI，只模拟 `opencode run --format json [--session ID]`。

FAKE_OC_MODE: ok | lie | fenced | prose | no_stop | mismatch
FAKE_OC_LOG:  每次调用追加一行 JSON（argv、stdin、OPENCODE_CONFIG_CONTENT）。
FAKE_OC_VERSION: `--version` 的输出（默认 1.19.6）
"""
import json
import os
import sys
import uuid

argv = sys.argv[1:]
if argv == ["--version"]:
    print(os.environ.get("FAKE_OC_VERSION", "1.19.6"))
    sys.exit(0)
stdin = sys.stdin.read()
mode = os.environ.get("FAKE_OC_MODE", "ok")
log = os.environ.get("FAKE_OC_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "stdin": stdin,
                             "config": os.environ.get("OPENCODE_CONFIG_CONTENT")}, ensure_ascii=False) + "\n")

sid = argv[argv.index("--session") + 1] if "--session" in argv else "ses_" + uuid.uuid4().hex[:20]
if mode == "mismatch" and "--session" in argv:
    sid = "ses_other"


def say(kind, **part):
    print(json.dumps({"type": kind, "sessionID": sid, "part": dict(part, sessionID=sid)}), flush=True)


implement = "bridge-implement" in argv
reply = {"verdict": "approve", "summary": "DeepSeek 测试摘要", "issues": [], "questions": []}
if implement:
    workdir = argv[argv.index("--dir") + 1]
    with open(os.path.join(workdir, "hello.txt"), "w", encoding="utf-8") as fh:
        fh.write("hi")
    claimed = ["hello.txt"] if mode != "lie" else ["other.txt"]
    reply = {"status": "done", "summary": "写好了", "files_changed": claimed, "notes": [], "questions": []}
text = json.dumps(reply, ensure_ascii=False)
if mode == "fenced":
    text = "好的，结果如下：\n```json\n" + text + "\n```"
elif mode == "two_fences":
    text = "示例：\n```python\nprint({'a': 1})\n```\n结果：\n```json\n" + text + "\n```"
elif mode == "prose":
    text = "我觉得没问题。"

say("step_start", type="step-start")
say("tool_use", type="tool", tool="read", state={"status": "completed"})
say("step_finish", type="step-finish", reason="tool-calls")
say("step_start", type="step-start")
say("text", type="text", text=text)
say("step_finish", type="step-finish", reason="length" if mode == "no_stop" else "stop")
