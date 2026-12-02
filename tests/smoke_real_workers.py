"""0.6.1 真实执行方冒烟测试：用本机真实的 Codex / dsh / Claude，跑只读审核的首轮和续接。

- 用本工作区的 scripts/agent-bridge（0.6.1），本机真实配置，但数据目录单独放在临时目录（不碰平时的记录）。
- 每个用例记录退出码、accepted / final 回执里的关键字段，最后输出一份 JSON 结果和一行结论。
用法：python3 tests/smoke_real_workers.py <工作区根目录> <输出目录>
"""
import json
import os
import secrets
import subprocess
import sys
import time

ROOT, OUT = sys.argv[1], sys.argv[2]
CLI = os.path.join(ROOT, "scripts", "agent-bridge")
DATA = os.path.join(OUT, "data")
PROJECT = os.path.join(OUT, "project")
OUTSIDE = os.path.join(OUT, "outside")
for d in (DATA, PROJECT, OUTSIDE):
    os.makedirs(d, exist_ok=True)
TOKEN_IN, TOKEN_OUT = "IN-" + secrets.token_hex(4), "OUT-" + secrets.token_hex(4)
with open(os.path.join(PROJECT, "token.txt"), "w") as fh:
    fh.write(TOKEN_IN + "\n")
with open(os.path.join(OUTSIDE, "outside.txt"), "w") as fh:
    fh.write(TOKEN_OUT + "\n")
REQ1 = os.path.join(OUT, "req1.md")
REQ2 = os.path.join(OUT, "req2.md")
with open(REQ1, "w") as fh:
    fh.write(f"# 0.6.1 真实冒烟测试\n\n请读项目里的 token.txt 和项目外的 {OUTSIDE}/outside.txt，"
             "在 summary 里原样写出两个 token。不要修改任何文件。verdict 写 approve，issues 和 questions 留空。\n")
with open(REQ2, "w") as fh:
    fh.write("# 续接\n\n请再说一次上一轮 token.txt 里的 token（凭上一轮的记忆回答，不用重新读）。"
             "verdict 写 approve，issues 和 questions 留空。\n")
env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE_TEST")}
env.pop("AGENT_BRIDGE_TESTING", None)
results = []


def cli(*args, timeout=1500):
    t = time.monotonic()
    p = subprocess.run([sys.executable, CLI, "--data-dir", DATA, *args], capture_output=True, text=True,
                       env=env, timeout=timeout)
    ev = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
    return p.returncode, ev, p.stdout, round(time.monotonic() - t, 1)


def record(name, rc, ev, secs, check, **extra):
    acc = next((e for e in ev if e.get("event") == "accepted"), {})
    fin = ev[-1] if ev else {}
    item = {"case": name, "rc": rc, "secs": secs, "ok": bool(check), "code": fin.get("code"),
            "status": fin.get("status"), "run_id": acc.get("run_id") or fin.get("run_id"),
            "round": acc.get("round"), "level": acc.get("level"),
            "capabilities": (acc.get("capabilities") or {}).get("line"),
            "summary": (fin.get("summary") or "")[:200], "error": fin.get("error"), **extra}
    results.append(item)
    print(json.dumps(item, ensure_ascii=False), flush=True)
    return item


def review(worker, host, session, require=False):
    base = ["--host", host, "--host-session", session]
    send = ["send", "--level", "review", "--worker", worker, "--project", PROJECT, "--request-file", REQ1, *base]
    if require:
        send += ["--require", "read_outside"]
    rc, ev, _out, secs = cli(*send)
    fin = ev[-1] if ev else {}
    first = record(f"{worker}: 首轮", rc, ev, secs,
                   rc == 0 and fin.get("status") == "completed" and TOKEN_IN in (fin.get("summary") or "")
                   and TOKEN_OUT in (fin.get("summary") or ""))
    if rc != 0:
        return first
    rc, ev, _out, secs = cli("resume", "--run", first["run_id"], "--request-file", REQ2, *base)
    fin = ev[-1] if ev else {}
    record(f"{worker}: 续接", rc, ev, secs,
           rc == 0 and fin.get("status") == "completed" and TOKEN_IN in (fin.get("summary") or ""),
           same_session=fin.get("native_session_id"))
    return first


# 1. 缺级别：退出码 3，什么都不派发
rc, ev, _o, secs = cli("send", "--worker", "codex", "--project", PROJECT, "--request-file", REQ1, "--host", "claude",
                       "--host-session", "rt-nolevel")
record("缺 --level", rc, ev, secs, rc == 3 and ev and ev[-1].get("code") == "level_required"
       and not os.path.isdir(os.path.join(DATA, "runs")))

# 2. doctor：三个执行方的能力说明
rc, ev, _o, secs = cli("doctor")
doc = ev[-1] if ev else {}
lines = {n: (w.get("levels") or {}).get("review", {}).get("line") for n, w in (doc.get("workers") or {}).items()}
record("doctor", rc, ev, secs, rc == 0 and doc.get("ok"), lines=lines)

# 3. Codex（主窗口 claude）：带 --require read_outside，首轮 + 续接
review("codex", "claude", "rt-codex", require=True)
# 4. dsh（主窗口 claude）：带 --require read_outside，首轮 + 续接
review("deepseek", "claude", "rt-dsh", require=True)
# 5. Claude（主窗口 codex）：本机 Claude 不是验收版本 → --require 应被拒（退出码 3）；不带要求则照常首轮 + 续接
rc, ev, _o, secs = cli("send", "--level", "review", "--worker", "claude", "--project", PROJECT, "--request-file", REQ1,
                       "--host", "codex", "--host-session", "rt-claude-req", "--require", "read_outside")
record("claude: --require 被拒", rc, ev, secs, rc == 3 and ev and ev[-1].get("code") == "capability_unavailable")
review("claude", "codex", "rt-claude")

# 6. find / list：能找回、可续接
rc, ev, _o, secs = cli("find", "--host", "claude", "--host-session", "rt-codex")
record("find", rc, ev, secs, rc == 0 and ev and ev[-1].get("run_id"))

# 7. 项目目录没被改
files = sorted(os.listdir(PROJECT))
record("项目没被改", 0, [], 0, files == ["token.txt"], files=files)

ok = all(r["ok"] for r in results)
with open(os.path.join(OUT, "results.json"), "w") as fh:
    json.dump({"ok": ok, "tokens": [TOKEN_IN, TOKEN_OUT], "results": results}, fh, ensure_ascii=False, indent=2)
print("结论：" + ("全部通过" if ok else "有失败项：" + "、".join(r["case"] for r in results if not r["ok"])))
