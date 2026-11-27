"""OpenCode CLI adapter（DeepSeek 等模型通过 OpenCode 接入；已在 opencode 1.19.6 上核对）。

要点：
- `opencode run --format json`：stdout 是 JSONL 事件，每个事件带 sessionID；
  文本在 type=text 的 part.text；一轮正常结束是最后一个 step_finish 的 part.reason == "stop"。
- 请求经 stdin 传入；续接用 `--session <id>`；推理强度用 `--variant`（如 low / high / max）。
- 只读：通过 OPENCODE_CONFIG_CONTENT 注入一个临时 agent `bridge-review`，
  权限默认全部拒绝，只放开 read / grep / glob / list 和读取项目外文件（external_directory）。
  OpenCode 没有系统级沙箱，靠的是工具权限；bash、编辑、联网、子任务都被拒绝。
- OpenCode 不强制 JSON schema：由桥接层把 schema 写进提示，回复里取出 JSON 后再校验。
"""

import json
import os

from .base import Adapter, RoundRequest, RoundResult  # noqa: F401
from .runner import run_stream
from .spec import AdapterSpec, TaskSpec, VersionPolicy
from .textjson import extract_json  # noqa: F401  （保留旧的导入位置）

REVIEW_AGENT = "bridge-review"
IMPLEMENT_AGENT = "bridge-implement"
_DENY_ALWAYS = {
    "bash": "deny", "webfetch": "deny", "websearch": "deny", "codesearch": "deny",
    "task": "deny", "todowrite": "deny", "skill": "deny", "doom_loop": "deny",
}
REVIEW_AGENT_CONFIG = {
    "agent": {
        REVIEW_AGENT: {
            "mode": "primary",
            "description": "agent-bridge 只读审核：只能读文件，不能写、不能执行命令",
            "permission": {
                "*": "deny",
                # 双保险：通配之外再显式拒绝会写入、执行、联网或派生的工具
                "edit": "deny", "write": "deny", "patch": "deny", "multiedit": "deny",
                **_DENY_ALWAYS,
                "read": "allow",
                "grep": "allow",
                "glob": "allow",
                "list": "allow",
                "external_directory": "allow",   # 用户允许只读任务读整台电脑
            },
        },
        IMPLEMENT_AGENT: {
            "mode": "primary",
            "description": "agent-bridge 写入任务：只能在工作目录（--dir）里读写文件，不能执行命令、不能碰目录外",
            "permission": {
                "*": "deny",
                **_DENY_ALWAYS,
                "read": "allow", "grep": "allow", "glob": "allow", "list": "allow",
                "edit": "allow", "write": "allow", "patch": "allow", "multiedit": "allow",
                "external_directory": "deny",    # 目录外既不能写也不能读
            },
        },
    }
}


def _json_objects_after(text, key):
    i = text.find(key)
    j = text.find("{", i)
    if i < 0 or j < 0:
        return None
    depth = 0
    for k in range(j, len(text)):
        depth += text[k] == "{"
        depth -= text[k] == "}"
        if depth == 0:
            try:
                return json.loads(text[j:k + 1])
            except ValueError:
                return None
    return None


def opencode_models(bin_path):
    """setup 用：`opencode models --verbose` 列出可选模型（最长 60 秒），再读默认模型。"""
    import re
    import subprocess
    models, default_model = [], None
    try:
        proc = subprocess.run([bin_path, "models", "--verbose"], capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
        names = re.findall(r"^([\w.-]+/[\w.:-]+)\s*$", proc.stdout, re.M)
        for name in dict.fromkeys(names):
            info = _json_objects_after(proc.stdout, name) or {}
            models.append({"model": name, "name": info.get("name") or name,
                           "efforts": list((info.get("variants") or {}).keys())})
    except (OSError, subprocess.TimeoutExpired):
        pass
    for cfg_name in ("opencode.json", "opencode.jsonc"):
        path = os.path.expanduser(os.path.join("~/.config/opencode", cfg_name))
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        m = re.search(r'"model"\s*:\s*"([^"]+)"', text)
        if m:
            default_model = m.group(1)
            break
    return models, default_model, None


class OpenCodeAdapter(Adapter):
    spec = AdapterSpec(
        id="opencode", agent="opencode", bin_names=("opencode",),
        tasks={"review": TaskSpec("tool_permissions", "临时 agent bridge-review：默认全部拒绝，只放开 read/grep/glob/list"),
               "implement": TaskSpec("tool_permissions",
                                     "临时 agent bridge-implement：只放开读写类工具，external_directory 拒绝")},
        reply_protocol="text_json",
        # 实测通过：1.19.6（headless run --format json 的权限、续接、事件样本）。0.4.0 起启用硬门槛
        version_policy=VersionPolicy(floors=("1.19.6",), newer="reject"),
        setup_aliases={"deepseek-oc": {"model_prefix": "deepseek/"}},
    )

    @classmethod
    def detect_models(cls, bin_path):
        return opencode_models(bin_path)

    def check(self):
        problems = []
        if not self.bin or not os.access(self.bin, os.X_OK):
            problems.append(f"opencode 不可执行：{self.bin}")
        return problems

    def build_cmd(self, req: RoundRequest):
        agent = IMPLEMENT_AGENT if req.task == "implement" else REVIEW_AGENT
        cmd = [self.bin, "run", "--format", "json", "--agent", agent, "--dir", req.project_dir]
        if req.model:
            cmd += ["-m", req.model]
        if req.effort:
            cmd += ["--variant", req.effort]
        if req.native_session_id:
            cmd += ["--session", req.native_session_id]
        return cmd

    def env(self):
        env = self.env_for_version()
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(REVIEW_AGENT_CONFIG)
        return env

    def env_for_version(self):
        env = self.base_env()
        node = self.cfg.get("node_bin")   # opencode 1.19 是原生程序，一般为空；脚本版启动器才需要
        if node:
            env["PATH"] = os.pathsep.join([os.path.dirname(node), env.get("PATH", "")])
        return env

    def run_round(self, req: RoundRequest) -> RoundResult:
        state = {"last_reason": None, "texts": [], "step_texts": []}

        def on_event(event, run):
            sid = event.get("sessionID")
            # 续接到了别的会话，或主会话事件里出现第二个 ID（子任务已被禁用）：运行器立即停止
            if sid and not run.session(sid, event.get("type")):
                return False
            kind = event.get("type")
            part = event.get("part") or {}
            if kind == "step_start":
                state["step_texts"] = []
            elif kind == "text" and part.get("text"):
                state["step_texts"].append(part["text"])
            elif kind == "step_finish":
                state["last_reason"] = part.get("reason")
                if state["step_texts"]:
                    state["texts"] = list(state["step_texts"])
            elif kind == "error":
                run.diag.append(event)
            return True

        run = run_stream(req, self.build_cmd(req), self.env(), on_event)
        completed = state["last_reason"] == "stop" and not run.error
        if completed and state["texts"]:
            with open(req.reply_tmp, "w", encoding="utf-8") as fh:
                fh.write(extract_json("\n".join(state["texts"])))
        return run.result(completed=completed)
