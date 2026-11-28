"""观测工具：收集 macOS 沙箱的拒绝记录，用来找出执行方在严格策略下最少需要放开什么（第 3 步），
以及以后执行方升级时复查（verify-worker）。只是诊断工具：没有日志 ≠ 没有被拒，最终以功能结果为准。

实测（macOS 27.2）：方案里写的 `subsystem == "com.apple.sandbox.reporting"` 在本机收不到；沙箱内核扩展以
`sender == "Sandbox"` 记录，消息形如 `Sandbox: sh(66178) deny(1) file-write-create /path`，事件本身的
processID 是 0（内核），进程号在消息里；同一条拒绝短时间重复时合并成 `N duplicate report for Sandbox: ...`。
用法：先 start()，再用 calibrate() 做一次已知会被拒的写入确认日志通路正常，然后运行要观测的命令，最后 stop()。
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

LOG = "/usr/bin/log"
PREDICATE = 'sender == "Sandbox"'
DENY_RE = re.compile(r"(?:(\d+) duplicate reports? for )?Sandbox: (.+?)\((\d+)\) deny\(\d+\) (\S+)(?: (.*))?$")


def parse(message):
    """解析一条沙箱拒绝消息；不是拒绝消息返回 None。"""
    m = DENY_RE.search(message or "")
    if not m:
        return None
    dup, process, pid, op, target = m.groups()
    return {"process": process, "pid": int(pid), "operation": op, "target": (target or "").strip(),
            "count": int(dup) if dup else 1}


class DenialWatcher:
    def __init__(self, log=LOG):
        self.log = log
        self.proc = None
        self.events = []
        self._lock = threading.Lock()
        self._reader = None

    def start(self):
        if sys.platform != "darwin" or not os.path.exists(self.log):
            raise RuntimeError("观测工具只支持 macOS（需要 /usr/bin/log）")
        self.proc = subprocess.Popen([self.log, "stream", "--style", "ndjson", "--predicate", PREDICATE],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        time.sleep(1.0)   # log stream 需要一点时间开始接收
        return self

    def _read(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                message = json.loads(line).get("eventMessage", "")
            except ValueError:
                continue
            event = parse(message)
            if event:
                event["at"] = time.time()
                with self._lock:
                    self.events.append(event)

    def calibrate(self, timeout=5):
        """在一个只放行临时目录的沙箱里，往范围外写一个带随机名的文件；能在日志里看到这条拒绝才算通路正常。"""
        from . import seatbelt
        with tempfile.TemporaryDirectory(prefix="ab-observe-") as tmp:
            tmp = os.path.realpath(tmp)
            inside = os.path.join(tmp, "in")
            os.mkdir(inside)
            marker = os.path.join(tmp, f"calibration-{os.getpid()}-{time.monotonic_ns()}")
            profile = seatbelt.build_profile([inside])
            subprocess.run(seatbelt.wrap(["/bin/sh", "-c", 'printf x > "$1"', "sh", marker], profile),
                           capture_output=True, timeout=15)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if any(marker in e["target"] for e in self.snapshot()):
                    return True
                time.sleep(0.2)
        return False

    def snapshot(self):
        with self._lock:
            return list(self.events)

    def stop(self, settle=2.0):
        """多等一会儿让最后的记录到达，再停。返回收集到的全部拒绝。"""
        time.sleep(settle)
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self._reader is not None:
            self._reader.join(timeout=5)
        return self.snapshot()


def summarize(events, since=None, processes=None, exclude_targets=()):
    """按 (操作, 目标) 汇总，可按开始时间、进程名过滤；返回按次数排序的列表。"""
    table = {}
    for e in events:
        if since is not None and e["at"] < since:
            continue
        if processes and e["process"] not in processes:
            continue
        if any(e["target"].startswith(x) for x in exclude_targets):
            continue
        key = (e["operation"], e["target"])
        row = table.setdefault(key, {"operation": e["operation"], "target": e["target"], "count": 0,
                                     "processes": set()})
        row["count"] += e["count"]
        row["processes"].add(e["process"])
    rows = sorted(table.values(), key=lambda r: (-r["count"], r["operation"], r["target"]))
    for r in rows:
        r["processes"] = sorted(r["processes"])
    return rows
