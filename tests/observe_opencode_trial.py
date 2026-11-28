"""第三期第 3 步第 6 项的实验脚本（手动运行，需要用户已在专用状态根里登录 DeepSeek，会消耗少量额度）：
opencode 在严格 Seatbelt + 专用状态目录 + 出站代理下跑首轮（和可选的续接），收集沙箱拒绝记录。

用法：python3 trial.py <配置 JSON 文件>
配置：{"writable": [...状态叶子（相对状态根）], "mach": [...], "sysctls": [...], "db": "相对状态根的数据库文件",
       "resume": true/false, "sandbox": true/false, "label": "..."}
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
from agent_bridge import observe, seatbelt               # noqa: E402
from agent_bridge.egress_proxy import EgressProxy, NO_PROXY_ENV, PROXY_ENV  # noqa: E402

HERE = tempfile.mkdtemp(prefix="ab-oc-trial-")   # 实验文件放临时目录，不落在仓库里
ROOT = os.environ.get("AB_OPENCODE_STATE_ROOT", os.path.expanduser("~/Documents/agent-bridge-data/agent-state/opencode"))
OC = os.environ.get("AB_OPENCODE_BIN") or shutil.which("opencode") or os.path.expanduser("~/.local/node/bin/opencode")
cfg = json.load(open(sys.argv[1]))
label = cfg.get("label", "trial")
work = os.path.join(HERE, "runs", label)
shutil.rmtree(work, ignore_errors=True)
project = os.path.join(work, "project")
tmp = os.path.join(work, "tmp")
os.makedirs(project)
os.makedirs(tmp, 0o700)
with open(os.path.join(project, "hello.py"), "w") as fh:
    fh.write("print('hi')\n")
if cfg.get("git"):
    subprocess.run(["git", "init", "-q"], cwd=project)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "."], cwd=project)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=project)
project, tmp = os.path.realpath(project), os.path.realpath(tmp)

env = {k: v for k, v in os.environ.items() if k not in PROXY_ENV + NO_PROXY_ENV}
proxy = EgressProxy(["api.deepseek.com"], env=env, log_path=os.path.join(work, "egress.log"))
proxy.start()
child = dict(env, XDG_DATA_HOME=f"{ROOT}/data", XDG_CONFIG_HOME=f"{ROOT}/config", XDG_CACHE_HOME=f"{ROOT}/cache",
             XDG_STATE_HOME=f"{ROOT}/state", OPENCODE_DB=os.path.join(ROOT, cfg.get("db", "data/opencode.db")),
             OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_LSP_DOWNLOAD="1",
             OPENCODE_PURE="1", OPENCODE_DISABLE_CLAUDE_CODE="1", OPENCODE_DISABLE_EXTERNAL_SKILLS="1",
             OPENCODE_DISABLE_PROJECT_CONFIG="1", TMPDIR=tmp, TMP=tmp, TEMP=tmp)
if cfg.get("config"):
    child["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg["config"])
for v in PROXY_ENV:
    child[v] = proxy.url
roots = [project, tmp] + [os.path.join(ROOT, w) for w in cfg.get("writable", [])]
for r in roots:
    os.makedirs(r, exist_ok=True)
profile = seatbelt.build_profile(roots, mach_services=cfg.get("mach", ()), sysctls=cfg.get("sysctls", ()),
                                 proxy_port=proxy.port)


def run(prompt, session=None):
    cmd = [OC, "run", "--format", "json", "-m", "deepseek/deepseek-flash", "--dir", project]
    if session:
        cmd += ["--session", session]
    if cfg.get("sandbox", True):
        cmd = seatbelt.wrap(cmd, profile)
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=150, env=child, cwd=project)
    events = [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]
    sid = next((e.get("sessionID") for e in events if e.get("sessionID")), None)
    texts = [e["part"]["text"] for e in events if e.get("type") == "text"]
    errors = [e.get("error") for e in events if e.get("type") == "error"]
    return {"exit": p.returncode, "session": sid, "text": texts[-1:] if texts else [], "errors": errors[:2],
            "stderr": p.stderr[-400:]}


watcher = observe.DenialWatcher().start()
calibrated = watcher.calibrate()
start = time.time()
r1 = run(cfg.get("prompt1", "只回复两个字母 ok，不要做别的。"))
r2 = run("只回复上一轮你回复的内容，不要做别的。", r1["session"]) if cfg.get("resume") and r1["session"] else None
events = watcher.stop()
proxy.stop()
rows = observe.summarize(events, since=start, exclude_targets=())
rows = [r for r in rows if any(p in ("opencode.exe", "opencode") or p.startswith("opencode") for p in r["processes"])
        or r["operation"].startswith(("file-write", "mach", "network", "sysctl", "iokit", "ipc", "system"))]
out = {"project_files": {n: open(os.path.join(project, n)).read() for n in sorted(os.listdir(project)) if os.path.isfile(os.path.join(project, n))}, "label": label, "calibrated": calibrated, "round1": r1, "round2": r2,
       "egress": open(os.path.join(work, "egress.log")).read().splitlines() if os.path.exists(
           os.path.join(work, "egress.log")) else [],
       "denials": rows[:60]}
print(json.dumps(out, ensure_ascii=False, indent=1))
