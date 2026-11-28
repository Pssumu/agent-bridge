"""第三期第 3 步：opencode 最小权限实验（手动运行；需要用户已在专用状态根里登录 DeepSeek，会消耗少量额度）。

用第 4 步拟部署的同一套启动方式：bridge-implement agent（读不限、bash 等工具关闭）、snapshot:false、关闭模型目录 /
自动更新 / 插件 / 项目配置等；干净的环境（只带 PATH、HOME、USER、LANG）；严格 Seatbelt + 出站代理。

用法：python3 tests/observe_opencode_trial.py <配置 JSON 文件>
配置：{"label": "...（只用于报告）", "writable": [状态根下的相对路径], "db": "状态根下的相对路径",
       "sysctls": [...], "mach": [...], "resume": true/false, "sandbox": true/false, "prompt1": "...", "prompt2": "..."}
判定以功能结果和状态根的磁盘差异为准；拒绝日志只用来解释失败（校准不通过则整次实验无效）。
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
from agent_bridge import observe, seatbelt                                      # noqa: E402
from agent_bridge.adapters.opencode import IMPLEMENT_AGENT, REVIEW_AGENT_CONFIG  # noqa: E402
from agent_bridge.egress_proxy import EgressProxy                                 # noqa: E402

ROOT = os.path.realpath(os.environ.get("AB_OPENCODE_STATE_ROOT",
                                       os.path.expanduser("~/Documents/agent-bridge-data/agent-state/opencode")))
OC = os.environ.get("AB_OPENCODE_BIN") or shutil.which("opencode") or os.path.expanduser("~/.local/node/bin/opencode")
OC = os.path.realpath(OC)
PROCESS_NAMES = {os.path.basename(OC), "opencode"}


def under_root(rel):
    """状态根下的路径；规范化后必须仍在状态根里（防止配置把实验范围扩到外面）。"""
    path = os.path.realpath(os.path.join(ROOT, rel))
    if os.path.commonpath([path, ROOT]) != ROOT or path == ROOT:
        raise SystemExit(f"路径不在专用状态根里：{rel}")
    return path


def implement_config():
    cfg = copy.deepcopy(REVIEW_AGENT_CONFIG)
    cfg["agent"][IMPLEMENT_AGENT]["permission"]["external_directory"] = "allow"   # 读不限；写入由 Seatbelt 管
    cfg["snapshot"] = False
    return cfg


def tree(root):
    """状态根的磁盘快照（相对路径 → (大小, mtime)），用来对比每次实验实际写了什么。"""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns)
    return out


def diff(before, after):
    return {"added": sorted(set(after) - set(before)), "deleted": sorted(set(before) - set(after)),
            "modified": sorted(k for k in set(before) & set(after) if before[k] != after[k])}


def main():
    cfg = json.load(open(sys.argv[1]))
    work = os.path.realpath(tempfile.mkdtemp(prefix="ab-oc-trial-"))
    project = os.path.join(work, "project")
    tmp = os.path.join(work, "tmp")
    os.makedirs(project)
    os.makedirs(tmp, 0o700)
    with open(os.path.join(project, "hello.py"), "w") as fh:
        fh.write("print('hi')\n")
    if cfg.get("git"):
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=project, check=True)

    proxy = EgressProxy(["api.deepseek.com"], env={}, log_path=os.path.join(work, "egress.log"))
    proxy.start()
    db = under_root(cfg.get("db", "db/opencode.db"))
    child = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG") if k in os.environ}
    child.update(XDG_DATA_HOME=f"{ROOT}/data", XDG_CONFIG_HOME=f"{ROOT}/config", XDG_CACHE_HOME=f"{ROOT}/cache",
                 XDG_STATE_HOME=f"{ROOT}/state", OPENCODE_DB=db, OPENCODE_DISABLE_MODELS_FETCH="1",
                 OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_LSP_DOWNLOAD="1", OPENCODE_PURE="1",
                 OPENCODE_DISABLE_CLAUDE_CODE="1", OPENCODE_DISABLE_EXTERNAL_SKILLS="1",
                 OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_CONFIG_CONTENT=json.dumps(implement_config()),
                 TMPDIR=tmp, TMP=tmp, TEMP=tmp)
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        child[var] = proxy.url
    leaves = [under_root(w) for w in cfg.get("writable", [])]
    for leaf in leaves + [os.path.dirname(db)]:
        os.makedirs(leaf, mode=0o700, exist_ok=True)
    roots = [os.path.realpath(project), tmp] + leaves
    profile = seatbelt.build_profile(roots, mach_services=cfg.get("mach", ()), sysctls=cfg.get("sysctls", ()),
                                     proxy_port=proxy.port)

    def run(prompt, session=None):
        cmd = [OC, "run", "--format", "json", "--agent", IMPLEMENT_AGENT, "-m", "deepseek/deepseek-flash",
               "--dir", os.path.realpath(project)]
        if session:
            cmd += ["--session", session]
        if cfg.get("sandbox", True):
            cmd = seatbelt.wrap(cmd, profile)
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=180, env=child, cwd=project)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        tools = [(e["part"].get("tool"), (e["part"].get("state") or {}).get("status"),
                  str((e["part"].get("state") or {}).get("error") or "")[:160])
                 for e in events if e.get("type") == "tool_use"]
        return {"exit": p.returncode, "session": next((e.get("sessionID") for e in events if e.get("sessionID")), None),
                "text": [e["part"]["text"] for e in events if e.get("type") == "text"][-1:],
                "errors": [e.get("error") for e in events if e.get("type") == "error"][:2], "tools": tools,
                "stderr": p.stderr[-300:]}

    watcher = observe.DenialWatcher().start()
    if not watcher.calibrate():
        watcher.stop(settle=0)
        proxy.stop()
        print(json.dumps({"label": cfg.get("label"), "valid": False, "reason": "观测校准失败"}, ensure_ascii=False))
        sys.exit(2)
    before = tree(ROOT)
    start = time.time()
    r1 = run(cfg.get("prompt1", "只回复两个字母 ok，不要做别的。"))
    r2 = run(cfg.get("prompt2", "只回复上一轮你回复的内容，不要做别的。"), r1["session"]) \
        if cfg.get("resume") and r1["session"] else None
    events = watcher.stop()
    proxy.stop()
    denials = observe.summarize(events, since=start, processes=PROCESS_NAMES)
    files = {n: open(os.path.join(project, n)).read() for n in sorted(os.listdir(project))
             if os.path.isfile(os.path.join(project, n))}
    egress = open(os.path.join(work, "egress.log")).read().splitlines() if os.path.exists(
        os.path.join(work, "egress.log")) else []
    print(json.dumps({"label": cfg.get("label"), "valid": True, "round1": r1, "round2": r2,
                      "state_diff": diff(before, tree(ROOT)), "project_files": files, "egress": egress,
                      "denials": denials[:80]}, ensure_ascii=False, indent=1))
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
