"""DeepSeek Harness（dsh）CLI adapter：DeepSeek 官方 harness 当执行方。

依据：deepseek-ai/deepseek-harness 的 packages/bundle/headless 文档，以及本机实测。

- `dsh --profile headless --json -`：请求经 stdin，cwd = 项目目录；续接 `--session-id <id>`
  （续接必须在同一工作目录，正好是项目目录）。
- 事件流（NDJSON）：session{sessionId} → status{phase} / text / thinking / tool_call / tool_result → final{text}。
  一轮完成 = 退出码 0 + 最后一个 turn_end（或 final.reason，新版才有）的 reason.kind == "completed"。
  runner 在回合外出错时写 error 事件、没有 final。
- 只读 / 写入：权限预设。环境变量 DSH_PERMISSION_MODE（read-only / workspace-write）新旧版本都认；
  新版本还支持 `--permission-mode` 和 `--approval-policy never`（headless 没有批准通道，never 直接拒绝需要批准的调用）。
  macOS 上 read-only 是 Seatbelt 沙箱：禁止写文件，读不限制（项目外的附件副本也能读），网络不限制。
- 额外收紧（每轮生成一个 --patch 覆盖层）：关掉 bash / 后台任务、联网搜索和抓取、子 agent、workflow、
  skills、AGENTS.md 指令、MCP 资源，只留文件读写和搜索工具。
- 模型：--patch 覆盖 agent-default-model（provider/model/reasoningEffort）；model 写成 "provider/model"，
  不带 provider 时用 deepseek-official。
- 认证：headless 不读桌面版保存的登录，只读环境变量 DEEPSEEK_API_KEY、<cwd>/.env、$DSH_HOME/.env。
- 不强制 JSON schema：由桥接层把 schema 写进提示，从 final.text 里取 JSON 再校验（同 OpenCode）。
"""

import json
import os
import re
import subprocess
import threading
import time

from .base import Adapter, RoundRequest, RoundResult
from .codex import CodexAdapter
from .opencode import extract_json

DEFAULT_PROVIDER = "deepseek-official"
# 实测通过的版本：不低于这个版本、且 major.minor 相同才启用。
VERIFIED_VERSION = (0, 2, 2)   # 实测：0.2.2-rc.5（2026-11-26）
# 新版本才有的命令行开关（旧版本只能靠 DSH_PERMISSION_MODE）
FLAGS_SINCE = (0, 2, 2)
APP_BIN = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"

# 每轮都关掉的插件行（id 来自 headless profile 的 --dump-default-config）
DISABLED_ROWS = (
    "tool-bash", "tool-pwsh", "tool-jobs",                     # 执行命令、后台任务
    "web", "web-search-deepseek", "web-deepseek-api", "web-fetch-http", "tool-web",   # 联网
    "tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-subagent-list-agents",
    "subagent-spawn-in-process", "subagent-fork-in-process", "subagent",              # 子 agent
    "agent-team", "tool-agent-team",                           # 0.2.2 新增：多 agent 协作（依赖子 agent）
    "tool-workflow", "workflow-ptc", "ptc-runtime", "tool-executor-ptc",   # workflow / 代码执行（PTC）
    "tool-skill", "skill-filesystem", "skill",                 # skills
    "agent-instructions",                                      # 项目里的 AGENTS.md
    "mcp-resources",
    "tool-goal", "goal-round-driver", "command-goal", "goal",  # 自动续跑目标
)
MODES = {"review": "read-only", "implement": "workspace-write"}


def parse_version(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def _yaml_str(value):
    return json.dumps(str(value), ensure_ascii=False)   # JSON 字符串也是合法的 YAML 标量


def build_patch(model=None, effort=None):
    lines = []
    for row in DISABLED_ROWS:
        lines += [f"- id: {row}", "  disabled: true"]
    if model or effort:
        provider, name = DEFAULT_PROVIDER, model
        if model and "/" in model:
            provider, name = model.split("/", 1)
        lines += ["- id: agent-default-model", "  config:", f"    provider: {_yaml_str(provider)}"]
        if name:
            lines.append(f"    model: {_yaml_str(name)}")
        if effort:
            lines.append(f"    reasoningEffort: {_yaml_str(effort)}")
    return "\n".join(lines) + "\n"


class DshAdapter(Adapter):
    name = "dsh"
    tasks = ("review", "implement")
    enforces_schema = False
    extra_env_remove = ("DSH_PERMISSION_MODE", "DSH_TOOLS_MODE")

    @property
    def bin(self):
        return self.cfg.get("bin")

    def version(self):
        try:
            out = subprocess.run([self.bin, "--version"], capture_output=True, text=True, timeout=60,
                                 env=self.base_env()).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None, ""
        return parse_version(out), out.strip()

    def check(self):
        if not self.bin or not os.access(self.bin, os.X_OK):
            return [f"dsh 不可执行：{self.bin}"]
        version, raw = self.version()
        if not version:
            return [f"读不到 dsh 版本：{raw or '无输出'}"]
        if not self.cfg.get("allow_unverified_version"):
            ok = version[:2] == VERIFIED_VERSION[:2] and version >= VERIFIED_VERSION
            if not ok:
                return [f"dsh 版本 {raw} 不在已验证范围（{'.'.join(map(str, VERIFIED_VERSION[:2]))}.x，"
                        f"≥ {'.'.join(map(str, VERIFIED_VERSION))}）；只读隔离需要重新实测。确认后可在配置里"
                        "给这个执行方加 \"allow_unverified_version\": true"]
        return []

    def build_cmd(self, req: RoundRequest, patch_path, version):
        cmd = [self.bin, "--profile", "headless", "--patch", patch_path, "--json"]
        if version and version >= FLAGS_SINCE:
            cmd += ["--permission-mode", MODES[req.task], "--approval-policy", "never"]
        if req.native_session_id:
            cmd += ["--session-id", req.native_session_id]
        cmd.append("-")
        return cmd

    def env(self, task="review"):
        env = self.base_env()
        env["DSH_PERMISSION_MODE"] = MODES[task]
        return env

    def run_round(self, req: RoundRequest) -> RoundResult:
        version, _raw = self.version()
        patch_path = os.path.join(os.path.dirname(req.stdout_path), "dsh.patch.yml")
        with open(patch_path, "w", encoding="utf-8") as fh:
            fh.write(build_patch(req.model, req.effort))
        cmd = self.build_cmd(req, patch_path, version)
        state = {"sid": None, "reason": None, "final": None, "texts": [], "diag": [],
                 "mismatch": False, "error": None, "conflict": None}
        deadline = time.monotonic() + req.timeout_s
        with open(req.stdout_path, "w", encoding="utf-8") as out, \
                open(req.stderr_path, "w", encoding="utf-8") as err:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                cwd=req.project_dir, env=self.env(req.task), start_new_session=True,
            )

            def check_sid(sid, kind):
                first = state["sid"] or req.native_session_id
                if first and sid != first:
                    state["mismatch"] = True
                    state["conflict"] = {"first": first, "got": sid, "event": kind}
                    CodexAdapter._stop(proc)
                    return False
                if not state["sid"]:
                    state["sid"] = sid
                    req.on_session_id(sid)
                return True

            def handle(event):
                kind = event.get("type")
                if kind in ("session", "final") and event.get("sessionId"):
                    if not check_sid(event["sessionId"], kind):
                        return False
                if kind == "status" and event.get("phase") == "turn_end":
                    state["reason"] = event.get("reason")
                    reason = event.get("reason") or {}
                    if reason.get("kind") != "completed":
                        state["diag"].append({"type": "turn_end", "reason": reason})
                elif kind == "text" and event.get("text"):
                    state["texts"].append(event["text"])
                elif kind == "final":
                    state["final"] = event
                    if "reason" in event:          # 新版本：final 带最终回合的 reason（可能为 null）
                        state["reason"] = event.get("reason")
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
                        if isinstance(event, dict) and not handle(event):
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

        reason = state["reason"] or {}
        completed = (state["final"] is not None and reason.get("kind") == "completed" and not state["error"])
        if not completed and state["final"] is None and not state["diag"]:
            state["diag"].append({"type": "bridge", "message": "没有收到 final 事件"})
        if completed:
            text = state["final"].get("text") or "\n".join(state["texts"])
            if text.strip():
                with open(req.reply_tmp, "w", encoding="utf-8") as fh:
                    fh.write(extract_json(text))
        return RoundResult(
            exit_code=proc.returncode,
            timed_out=timed_out and not state["mismatch"],
            native_session_id=state["sid"],
            completed=completed,
            diagnostics=state["diag"],
            error=state["error"],
            session_conflict=state["conflict"],
        )
