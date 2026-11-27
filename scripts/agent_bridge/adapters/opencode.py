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
import re
import subprocess
import threading
import time

from .base import Adapter, RoundRequest, RoundResult
from .codex import CodexAdapter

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


def extract_json(text):
    """从回复文本里取出 JSON 对象。依次尝试：每个 ``` 代码块 → 整段 → 第一个 { 到最后一个 }。
    返回第一个能解析成对象的候选；都不行就原样返回最后一个候选，让桥接层记为 bad_json（不修补、不猜）。"""
    candidates = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(.*?)\s*```", text, re.S)]
    candidates.append(text.strip())
    if "{" in text and "}" in text:
        candidates.append(text[text.index("{"): text.rindex("}") + 1])
    for cand in candidates:
        try:
            if isinstance(json.loads(cand), dict):
                return cand
        except ValueError:
            continue
    return candidates[-1]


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
        cmd = self.build_cmd(req)
        state = {"sid": None, "last_reason": None, "texts": [], "step_texts": [], "diag": [],
                 "mismatch": False, "error": None, "conflict": None}
        deadline = time.monotonic() + req.timeout_s
        with open(req.stdout_path, "w", encoding="utf-8") as out, \
                open(req.stderr_path, "w", encoding="utf-8") as err:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                cwd=req.project_dir, env=self.env(), start_new_session=True,
            )

            def handle(event):
                sid = event.get("sessionID")
                if sid:
                    first = state["sid"] or req.native_session_id
                    if first and sid != first:
                        # 续接到了别的会话，或主会话事件里出现第二个 ID（子任务已被禁用）：立即停止
                        state["mismatch"] = True
                        state["conflict"] = {"first": first, "got": sid, "event": event.get("type")}
                        CodexAdapter._stop(proc)
                        return False
                    if not state["sid"]:
                        state["sid"] = sid
                        req.on_session_id(sid)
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
                    state["diag"].append(event)
                return True

            def pump():
                try:
                    for raw in proc.stdout:
                        line = raw.decode("utf-8", errors="replace")
                        out.write(line)
                        out.flush()
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if not handle(event):
                            return
                except Exception as exc:
                    state["error"] = f"读取执行方输出失败：{exc}"
                    CodexAdapter._stop(proc, grace=2)

            def feed():
                try:
                    proc.stdin.write(req.prompt.encode("utf-8"))
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    state["diag"].append({"type": "stdin", "message": "执行方提前关闭了输入"})

            reader = threading.Thread(target=pump, daemon=True)
            writer = threading.Thread(target=feed, daemon=True)
            reader.start()
            writer.start()
            timed_out = False
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                CodexAdapter._stop(proc)
            except BaseException:
                CodexAdapter._stop(proc)
                raise
            if CodexAdapter._group_alive(proc.pid):
                CodexAdapter._stop(proc, grace=2)
            reader.join(timeout=10)
            writer.join(timeout=1)
            if reader.is_alive() and not state["error"]:
                state["error"] = "执行方输出没有读完（管道仍被占用）"
            for pipe in (proc.stdout, proc.stdin):
                try:
                    pipe.close()
                except OSError:
                    pass

        completed = state["last_reason"] == "stop" and not state["error"]
        if completed and state["texts"]:
            with open(req.reply_tmp, "w", encoding="utf-8") as fh:
                fh.write(extract_json("\n".join(state["texts"])))
        return RoundResult(
            exit_code=proc.returncode,
            timed_out=timed_out and not state["mismatch"],
            native_session_id=state["sid"],
            completed=completed,
            diagnostics=state["diag"],
            error=state["error"],
            session_conflict=state["conflict"],
        )
