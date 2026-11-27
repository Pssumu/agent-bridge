#!/usr/bin/env python3
"""用真实 CLI 采集事件流样本（首轮 + 续接），脱敏后存进 tests/fixtures/<adapter>/<版本>/。

会消耗少量额度，只在执行方升级、或需要新样本时手动运行：
    python3 tests/capture_fixtures.py codex claude deepseek deepseek-oc
    python3 tests/capture_fixtures.py --smoke codex ...   # 只跑一遍确认能用，不保存样本

参数是配置里的执行方名（读 ~/.config/agent-bridge/config.json，或 AGENT_BRIDGE_CONFIG）。
每个执行方在临时目录里跑一个极小的只读审核，再续接一轮；样本用于 tests/test_adapters.py 回放。
"""

import json
import os
import re
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge.adapters import get_adapter            # noqa: E402
from agent_bridge.adapters.base import RoundRequest      # noqa: E402
from agent_bridge.config import load_config, skill_file  # noqa: E402

SCHEMA = skill_file("schemas", "review.schema.json")
PROMPTS = [
    "只读审核：读当前目录的 README.md，判断它是否只有一行。不要修改任何文件。",
    "续接：上一轮的结论不变的话，再给一次同样的结论。不要修改任何文件。",
]
SENSITIVE_KEYS = {"email", "account", "organization", "org_id", "user_id", "accountUuid", "api_key", "apiKey"}


def schema_note():
    with open(SCHEMA, encoding="utf-8") as fh:
        text = fh.read().strip()
    return ("\n\n=== 回复格式（必须遵守）===\n最后只输出一个符合下面 JSON Schema 的 JSON 对象，"
            "不要输出其他文字、不要用 Markdown 包裹。\n" + text + "\n")


def version_of(adapter):
    import subprocess
    try:
        out = subprocess.run([adapter.cfg["bin"], "--version"], capture_output=True, text=True, timeout=60,
                             env=adapter.base_env())
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    m = re.search(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?", out.stdout + out.stderr)
    return m.group(0) if m else "unknown"


# Claude 的 init / rate_limit 事件带本机插件、skills、套接字路径和额度信息：只留 adapter 和测试用得到的字段
CLAUDE_INIT_KEEP = {"type", "subtype", "session_id", "cwd", "tools", "mcp_servers", "model", "permissionMode",
                    "apiKeySource", "claude_code_version", "output_style", "uuid"}


def trim_event(event):
    if not isinstance(event, dict):
        return event
    if event.get("type") == "system" and event.get("subtype") == "init" and "claude_code_version" in event:
        return {k: v for k, v in event.items() if k in CLAUDE_INIT_KEEP}
    if event.get("type") == "system" and event.get("subtype") == "commands_changed":
        return dict(event, commands="<redacted>")
    if event.get("type") == "rate_limit_event":
        return {k: ("<redacted>" if k == "rate_limit_info" else v) for k, v in event.items()}
    return event


def scrub(obj, replacements):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if k in SENSITIVE_KEYS else scrub(v, replacements)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v, replacements) for v in obj]
    if isinstance(obj, str):
        for old, new in replacements:
            obj = obj.replace(old, new)
        return obj
    return obj


def sanitize(src, dst, replacements):
    with open(src, encoding="utf-8", errors="replace") as fh, open(dst, "w", encoding="utf-8") as out:
        for line in fh:
            line = line.rstrip("\n")
            try:
                event = json.loads(line)
            except ValueError:
                text = line
                for old, new in replacements:
                    text = text.replace(old, new)
                out.write(text + "\n")
                continue
            out.write(json.dumps(scrub(trim_event(event), replacements), ensure_ascii=False) + "\n")


def capture(cfg, worker, save=True):
    wcfg = cfg["workers"][worker]
    adapter = get_adapter(wcfg)
    version = version_of(adapter)
    tmp = tempfile.mkdtemp(prefix="ab-capture-")
    project = os.path.join(tmp, "project")
    os.makedirs(project)
    with open(os.path.join(project, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("# demo\n")
    dest = os.path.join(ROOT, "tests", "fixtures", wcfg["adapter"], version) if save \
        else os.path.join(tmp, "smoke")
    os.makedirs(dest, exist_ok=True)
    real_tmp = os.path.realpath(tmp)
    replacements = [(real_tmp, "<tmp>"), (tmp, "<tmp>"), (os.path.expanduser("~"), "~"),
                    (os.path.basename(os.path.expanduser("~")), "<user>")]
    sid, summary = None, []
    try:
        for n, text in enumerate(PROMPTS, 1):
            rdir = os.path.join(tmp, f"r{n}")
            os.makedirs(rdir)
            prompt = text if getattr(adapter, "enforces_schema", True) else text + schema_note()
            req = RoundRequest(prompt=prompt, project_dir=project, schema_path=SCHEMA,
                               reply_tmp=os.path.join(rdir, "reply.json"),
                               stdout_path=os.path.join(rdir, "stdout.jsonl"),
                               stderr_path=os.path.join(rdir, "stderr.log"), timeout_s=600,
                               model=wcfg.get("model"), effort=wcfg.get("effort"),
                               native_session_id=sid, task="review")
            result = adapter.run_round(req)
            summary.append({"round": n, "exit_code": result.exit_code, "completed": result.completed,
                            "session": bool(result.native_session_id), "error": result.error})
            sid = sid or result.native_session_id
            sanitize(req.stdout_path, os.path.join(dest, f"round{n}.jsonl"), replacements)
            if not (result.completed and sid):
                break
        with open(os.path.join(dest, "README.md"), "w", encoding="utf-8") as fh:
            fh.write(f"# {wcfg['adapter']} {version}\n\n由 tests/capture_fixtures.py 采集（脱敏）。"
                     "round1 是首轮，round2 是续接同一会话。\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"worker": worker, "adapter": wcfg["adapter"], "version": version, "dest": dest, "rounds": summary}


def main(argv):
    save = "--smoke" not in argv
    cfg = load_config()
    for name in [a for a in argv if a != "--smoke"]:
        print(json.dumps(capture(cfg, name, save=save), ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])
