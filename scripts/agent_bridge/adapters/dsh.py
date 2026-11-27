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

from .base import Adapter, RoundRequest, RoundResult  # noqa: F401
from .runner import run_stream
from .spec import AdapterSpec, TaskSpec, VersionPolicy
from .textjson import extract_json
from .versions import at_least

DEFAULT_PROVIDER = "deepseek-official"
# 新版本才有的命令行开关（旧版本只能靠 DSH_PERMISSION_MODE）。实测 0.2.2-rc.5 已支持；
# 按语义化版本 0.2.2-rc.5 < 0.2.2，所以下限写成实测的预发行版本本身。
FLAGS_SINCE = "0.2.2-rc.5"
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
    spec = AdapterSpec(
        id="dsh", agent="deepseek", bin_names=("dsh",), known_locations=(APP_BIN,),
        tasks={"review": TaskSpec("sandbox", "DSH_PERMISSION_MODE=read-only（≥ 0.2.2-rc.5 另加 --permission-mode "
                                             "read-only --approval-policy never）+ --patch 关掉执行命令、联网、子 agent"),
               "implement": TaskSpec("sandbox", "DSH_PERMISSION_MODE=workspace-write（同上）+ 同一 --patch")},
        reply_protocol="text_json",
        # 实测通过：0.2.2-rc.5（2026-11-26）。只认 0.2.x 且不低于它；预发行按语义化版本比较
        version_policy=VersionPolicy(floors=("0.2.2-rc.5",), newer="reject", probe_timeout=60),
        setup_aliases={"deepseek": {}},
    )
    extra_env_remove = ("DSH_PERMISSION_MODE", "DSH_TOOLS_MODE")

    def check(self):
        if not self.bin or not os.access(self.bin, os.X_OK):
            return [f"dsh 不可执行：{self.bin}"]
        return []

    def flags_supported(self):
        """同一份探测结果决定启动参数：认得出、且不低于 FLAGS_SINCE 才传命令行开关。"""
        if self.probe is None:
            self.version_check()
        parsed = self.probe.parsed if self.probe else None
        return bool(parsed) and at_least(parsed, FLAGS_SINCE)

    def build_cmd(self, req: RoundRequest, patch_path, flags):
        cmd = [self.bin, "--profile", "headless", "--patch", patch_path, "--json"]
        if flags:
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
        flags = self.flags_supported()
        patch_path = os.path.join(os.path.dirname(req.stdout_path), "dsh.patch.yml")
        with open(patch_path, "w", encoding="utf-8") as fh:
            fh.write(build_patch(req.model, req.effort))
        cmd = self.build_cmd(req, patch_path, flags)
        state = {"reason": None, "final": None, "texts": []}

        def on_event(event, run):
            kind = event.get("type")
            if kind in ("session", "final") and event.get("sessionId"):
                if not run.session(event["sessionId"], kind):
                    return False
            if kind == "status" and event.get("phase") == "turn_end":
                state["reason"] = event.get("reason")
                reason = event.get("reason") or {}
                if reason.get("kind") != "completed":
                    run.diag.append({"type": "turn_end", "reason": reason})
            elif kind == "text" and event.get("text"):
                state["texts"].append(event["text"])
            elif kind == "final":
                state["final"] = event
                if "reason" in event:          # 新版本：final 带最终回合的 reason（可能为 null）
                    state["reason"] = event.get("reason")
            elif kind == "error":
                run.diag.append(event)
            return True

        run = run_stream(req, cmd, self.env(req.task), on_event)
        reason = state["reason"] or {}
        completed = (state["final"] is not None and reason.get("kind") == "completed" and not run.error)
        if not completed and state["final"] is None and not run.diag:
            run.diag.append({"type": "bridge", "message": "没有收到 final 事件"})
        if completed:
            text = state["final"].get("text") or "\n".join(state["texts"])
            if text.strip():
                with open(req.reply_tmp, "w", encoding="utf-8") as fh:
                    fh.write(extract_json(text))
        return run.result(completed=completed)
