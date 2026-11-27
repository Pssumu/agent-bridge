"""执行方版本：一次探测，同一份结果用于门槛判断和启动参数选择。"""

import re
import subprocess
from dataclasses import dataclass
from typing import Optional

SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")
MAX_OUTPUT = 4096


def parse(text):
    """'0.2.2-rc.5' → ((0, 2, 2), ('rc', 5))；没有预发行部分时第二项为 None。解析不了返回 None。"""
    m = SEMVER.search(text or "")
    if not m:
        return None
    pre = None
    if m.group(4):
        pre = tuple(int(p) if p.isdigit() else p for p in m.group(4).split("."))
    return tuple(int(x) for x in m.groups()[:3]), pre


def _pre_key(pre):
    # 语义化版本：有预发行 < 没有预发行；预发行标识逐段比较，数字 < 文字
    if pre is None:
        return (1,)
    return (0,) + tuple((0, p, "") if isinstance(p, int) else (1, 0, p) for p in pre)


def key(parsed):
    core, pre = parsed
    return core, _pre_key(pre)


def at_least(parsed, floor_text):
    return key(parsed) >= key(parse(floor_text))


@dataclass
class Probe:
    status: str                    # ok / unverified / probe_failed
    version: Optional[str] = None  # 解析出的版本号文本
    parsed: Optional[tuple] = None
    raw: str = ""
    reason: str = ""               # 探测失败或未验证的原因
    newer: bool = False            # 比已验证的发行线都新（policy.newer="warn" 时放行）

    def text(self):
        return self.version or (self.raw.strip()[:80] or "无输出")


def probe(bin_path, env, policy):
    """运行 `<bin> --version` 并按策略判断。只读：不改任何东西。"""
    try:
        p = subprocess.run([bin_path, "--version"], capture_output=True, timeout=policy.probe_timeout, env=env,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return Probe("probe_failed", reason="timeout")
    except OSError as exc:
        return Probe("probe_failed", reason=f"not_started: {exc.strerror or exc}")
    out = (p.stdout or b"") + b"\n" + (p.stderr or b"")
    raw = out.decode("utf-8", errors="replace")
    if len(out) > MAX_OUTPUT:
        return Probe("probe_failed", raw=raw[:200], reason="output_too_large")
    if p.returncode != 0:
        return Probe("probe_failed", raw=raw[:200], reason=f"exit_{p.returncode}")
    parsed = parse(raw)
    if not parsed:
        return Probe("probe_failed", raw=raw[:200], reason="no_version")
    return judge(parsed, raw, policy)


def judge(parsed, raw, policy):
    text = ".".join(map(str, parsed[0])) + ("-" + ".".join(map(str, parsed[1])) if parsed[1] else "")
    lines = {parse(f)[0][:2]: f for f in policy.floors}
    line = parsed[0][:2]
    if line in lines:
        if at_least(parsed, lines[line]):
            return Probe("ok", text, parsed, raw)
        return Probe("unverified", text, parsed, raw, reason=f"below_floor {lines[line]}")
    if line > max(lines):
        if policy.newer == "warn":
            return Probe("ok", text, parsed, raw, newer=True)
        return Probe("unverified", text, parsed, raw, reason="newer_line")
    return Probe("unverified", text, parsed, raw, reason="older_or_unknown_line")


def describe_floors(policy):
    return "、".join(f"{'.'.join(map(str, parse(f)[0][:2]))}.x ≥ {f}" for f in policy.floors)
