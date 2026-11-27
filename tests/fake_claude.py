#!/usr/bin/env python3
"""假的 claude CLI，只模拟 `claude -p --output-format stream-json ... [--resume ID]` 和 `claude --version`。
事件形态来自 claude 2.1.316 的真实输出（脱敏）。

FAKE_CLAUDE_MODE: ok | is_error | no_structured | multi_result | init_result_conflict | resume_mismatch
                  | late_conflict | exit_nonzero | timeout
FAKE_CLAUDE_VERSION: --version 的输出（默认 2.1.316 (Claude Code)）
FAKE_CLAUDE_LOG: 每次调用追加一行 JSON（argv、stdin、cwd、env 里的宿主标记）。
"""
import json
import os
import sys
import time
import uuid

argv = sys.argv[1:]
if argv == ["--version"]:
    print(os.environ.get("FAKE_CLAUDE_VERSION", "2.1.316 (Claude Code)"))
    sys.exit(0)

stdin = sys.stdin.read()
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
log = os.environ.get("FAKE_CLAUDE_LOG")
if log:
    markers = {k: os.environ[k] for k in ("CLAUDECODE", "CODEX_THREAD_ID", "AGENT_BRIDGE_HOST",
                                          "CODEX_SANDBOX", "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_OAUTH_TOKEN")
               if k in os.environ}
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "stdin": stdin, "cwd": os.getcwd(), "env": markers},
                            ensure_ascii=False) + "\n")

resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
sid = resume or str(uuid.uuid4())
if mode == "resume_mismatch" and resume:
    sid = str(uuid.uuid4())


def say(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


say({"type": "system", "subtype": "init", "session_id": sid, "tools": ["Glob", "Grep", "Read", "StructuredOutput"],
     "mcp_servers": [], "permissionMode": "dontAsk", "apiKeySource": "none"})
if mode == "timeout":
    time.sleep(120)
say({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": "..."}]}})
if mode == "late_conflict":
    say({"type": "assistant", "session_id": str(uuid.uuid4()), "message": {"content": []}})
    time.sleep(120)   # 桥接层应立即停止，不等超时

tools = argv[argv.index("--tools") + 1] if "--tools" in argv else ""
implement = "Write" in tools.split(",")
if implement:
    # 写入任务：只在 cwd（项目目录）里写
    with open(os.path.join(os.getcwd(), "hello.txt"), "w", encoding="utf-8") as fh:
        fh.write("hi")
    reply = {"status": "done", "summary": "Claude 写好了", "files_changed": ["hello.txt"], "notes": [],
             "questions": []}
else:
    reply = {"verdict": "approve", "summary": "Claude 测试摘要", "issues": [], "questions": []}
result = {"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
          "result": json.dumps(reply, ensure_ascii=False), "structured_output": reply, "num_turns": 2}
if mode == "is_error":
    result.update(is_error=True, structured_output=None, result="There's an issue with the selected model")
elif mode == "no_structured":
    result.pop("structured_output")
elif mode == "init_result_conflict":
    result["session_id"] = str(uuid.uuid4())
say(result)
if mode == "multi_result":
    say(result)
sys.exit(1 if mode in ("is_error", "exit_nonzero") else 0)
