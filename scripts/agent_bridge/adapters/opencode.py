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

from .base import Adapter, RoundRequest, RoundResult
from .runner import run_stream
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


class OpenCodeAdapter(Adapter):
    name = "opencode"
    tasks = ("review", "implement")
    enforces_schema = False

    @property
    def bin(self):
        return self.cfg.get("bin")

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
        env = self.base_env()
        node = self.cfg.get("node_bin")   # opencode 1.19 是原生程序，一般为空；脚本版启动器才需要
        if node:
            env["PATH"] = os.pathsep.join([os.path.dirname(node), env.get("PATH", "")])
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(REVIEW_AGENT_CONFIG)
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
        return RoundResult(
            exit_code=run.exit_code,
            timed_out=run.reported_timeout,
            native_session_id=run.sid,
            completed=completed,
            diagnostics=run.diag,
            error=run.error,
            session_conflict=run.conflict,
        )
