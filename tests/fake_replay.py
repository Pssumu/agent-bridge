#!/usr/bin/env python3
"""回放真实 CLI 样本（tests/fixtures/<adapter>/<版本>/roundN.jsonl）的假执行方。

FAKE_REPLAY_FILE: 要回放的样本文件；FAKE_REPLAY_VERSION: `--version` 的输出。
Codex 的回复在 `-o` 文件里：回放时把样本里最后一条 agent_message 的文字写进去（真实 Codex 也是这样）。
"""
import json
import os
import sys

argv = sys.argv[1:]
if argv == ["--version"]:
    print(os.environ.get("FAKE_REPLAY_VERSION", ""))
    sys.exit(0)
sys.stdin.read()
last_message = None
with open(os.environ["FAKE_REPLAY_FILE"], encoding="utf-8") as fh:
    for line in fh:
        sys.stdout.write(line)
        sys.stdout.flush()
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if isinstance(item, dict) and item.get("type") == "agent_message":
            last_message = item.get("text")
if "-o" in argv and last_message is not None:
    with open(argv[argv.index("-o") + 1], "w", encoding="utf-8") as fh:
        fh.write(last_message)
sys.exit(0)
