#!/usr/bin/env python3
"""按脚本输出的通用假执行方 CLI，给 tests/test_adapters.py 刻画各 adapter 的事件处理用。

FAKE_SCRIPT 指向一个 JSON 文件：
  {"version": "1.2.3",            # `--version` 的输出（缺省用 FAKE_SCRIPT_VERSION，再缺省输出空行）
   "raw": ["ff fe 0a", ...],      # 先输出的原始字节（十六进制，可选）
   "lines": ["...", ...],         # 依次输出到 stdout 的行；"{SID}" 换成会话 ID
   "sleep": {"1": 1.5},           # 输出第 N 行（从 0 起）之后睡几秒
   "reply": "...",                # 有 -o 参数时写进这个文件（Codex 的回复文件）
   "child": {"ignore_term": true,  # 先启动一个子进程（pid 写进 FAKE_SCRIPT_CHILD）：
             "setsid": false},     #   ignore_term 忽略 SIGTERM；setsid 逃出进程组并占着 stdout
   "flood": {"stream": "stdout", "bytes": 100000, "newline": false},   # 最后灌一大段输出
   "hang": 60,                    # 最后睡几秒
   "exit": 0}
会话 ID：续接参数（--resume / --session / --session-id / codex 的 `resume ... <id> -`）给了就用它，
否则 FAKE_SCRIPT_SID，再否则 "sid-new"。FAKE_SCRIPT_LOG 有值时追加一行 argv。
`mcp list --json`（codex 只读审核派发前的查询）输出 "mcp_list"（缺省 []），不记日志。
"""
import json
import os
import sys
import time

argv = sys.argv[1:]
with open(os.environ["FAKE_SCRIPT"], encoding="utf-8") as fh:
    script = json.load(fh)
if argv == ["--version"]:
    print(script.get("version", os.environ.get("FAKE_SCRIPT_VERSION", "")))
    sys.exit(0)
if "mcp" in argv and "list" in argv:
    # codex 只读审核派发前要读生效的 MCP（0.6.0）：报告“没有服务器”，不记进 FAKE_SCRIPT_LOG（调用次数不变）
    print(script.get("mcp_list", "[]"))
    sys.exit(0)
sys.stdin.read()
log = os.environ.get("FAKE_SCRIPT_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "env_mode": os.environ.get("DSH_PERMISSION_MODE")}) + "\n")

sid = os.environ.get("FAKE_SCRIPT_SID", "sid-new")
for flag in ("--resume", "--session", "--session-id"):
    if flag in argv:
        sid = argv[argv.index(flag) + 1]
if "exec" in argv and "resume" in argv:
    sid = argv[-2]
sid = os.environ.get("FAKE_SCRIPT_FORCE_SID", sid)

child = script.get("child")
if child:
    import subprocess
    code = "import signal,time\n"
    if child.get("ignore_term"):
        code += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    code += "time.sleep(120)\n"
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=bool(child.get("setsid")))
    if os.environ.get("FAKE_SCRIPT_CHILD"):
        with open(os.environ["FAKE_SCRIPT_CHILD"], "w") as fh:
            fh.write(str(proc.pid))
for chunk in script.get("raw", []):
    sys.stdout.buffer.write(bytes.fromhex(chunk))
    sys.stdout.buffer.flush()
for i, line in enumerate(script.get("lines", [])):
    sys.stdout.write(line.replace("{SID}", sid) + "\n")
    sys.stdout.flush()
    pause = (script.get("sleep") or {}).get(str(i))
    if pause:
        time.sleep(pause)
flood = script.get("flood")
if flood:
    stream = sys.stdout.buffer if flood.get("stream", "stdout") == "stdout" else sys.stderr.buffer
    piece = b"x" * 65536
    left = flood["bytes"]
    try:
        while left > 0:
            stream.write(piece[:left])
            left -= len(piece)
        if flood.get("newline"):
            stream.write(b"\n")
        stream.flush()
    except BrokenPipeError:
        pass
if script.get("hang"):
    time.sleep(script["hang"])
if "-o" in argv and script.get("reply") is not None:
    with open(argv[argv.index("-o") + 1], "w", encoding="utf-8") as fh:
        fh.write(script["reply"])
sys.exit(script.get("exit", 0))
