"""Claude Code CLI adapter（执行方 Claude；已在 claude 2.1.316 上实测，只支持 review）。

要点（来自 2026-11 实测和 Codex 三轮审核）：
- `claude -p --output-format stream-json --verbose`，请求经 stdin，cwd = 项目目录；续接 `--resume <id>`。
- 只读与隔离靠参数组合（不是系统沙箱），首轮和续接用同一组：
    --safe-mode               关闭 CLAUDE.md、skills、插件、hooks、MCP 等自定义（托管策略除外）
    --setting-sources ""      不读 user / project / local 设置文件
    --strict-mcp-config       不加载任何 MCP（包括 claude.ai 连接器），不传 --mcp-config
    --tools Read,Grep,Glob    模型只能看到这三个内置工具（另有 StructuredOutput 用于结构化输出）
    --allowedTools Read,Grep,Glob   预先批准读取类工具，项目外的附件副本也能读
    --disallowedTools mcp__*  双保险
    --permission-mode dontAsk 其余需要确认的调用一律拒绝
  实测：项目 hook、项目 MCP、CLAUDE.md 都不触发；写文件、执行命令被拒；能读项目外文件；续接 ID 不变；
  走订阅登录（不用 --bare：--bare 不读订阅凭据）。
- 回复：`--json-schema` 传 schema 的 JSON 文本；结构化结果在 result 事件的 structured_output。
  只有 type=result、subtype=success、is_error=false、structured_output 是对象才算完成
  （实测：模型名错误时 subtype 仍是 success，但 is_error=true）。
- 会话 ID：system/init 和 result 顶层的 session_id；见到即持久化，之后不一致立即停止。
- 托管策略（企业管理员下发的 hooks / MCP / 辅助命令）仍会生效，本地只能检查托管配置文件；
  服务器下发的策略本地检测不到，见 references/hosts.md。
"""

import json
import os
import re
import subprocess
import sys

from .base import Adapter, RoundRequest, RoundResult
from .runner import run_stream

READ_TOOLS = "Read,Grep,Glob"
# 实测通过的版本：同一 major.minor 且不低于这个版本才启用；更高的 minor/major 需要重新实测。
VERIFIED_VERSION = (2, 1, 316)
# 本地托管配置的官方位置。存在任意一个就拒绝启用（托管 hooks / MCP / helper 不受 --safe-mode 控制）。
MANAGED_PATHS = {
    "darwin": ["/Library/Application Support/ClaudeCode/managed-settings.json",
               "/Library/Application Support/ClaudeCode/managed-settings.d",
               "/Library/Application Support/ClaudeCode/managed-mcp.json",
               "/Library/Managed Preferences/com.anthropic.claudecode.plist"],
    "linux": ["/etc/claude-code/managed-settings.json",
              "/etc/claude-code/managed-settings.d",
              "/etc/claude-code/managed-mcp.json"],
}
# 除宿主标记外还要移除的：会改变子进程行为、且应该由我们显式控制的变量。
# CLAUDE_CODE_SIMPLE=1 等于 --bare（不读订阅凭据）；CLAUDE_EFFORT 会盖过 --effort；
# CLAUDE_CODE_SAFE_MODE 由 --safe-mode 自己设置。认证变量（CLAUDE_CODE_OAUTH_TOKEN、ANTHROPIC_*）保留。
EXTRA_REMOVE = ("CLAUDE_CODE_SIMPLE", "CLAUDE_EFFORT", "CLAUDE_CODE_SAFE_MODE")


def parse_version(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


class ClaudeAdapter(Adapter):
    name = "claude"
    tasks = ("review",)
    enforces_schema = True
    extra_env_remove = EXTRA_REMOVE

    @property
    def bin(self):
        return self.cfg.get("bin")

    def check(self):
        problems = []
        if not self.bin or not os.access(self.bin, os.X_OK):
            return [f"claude 不可执行：{self.bin}"]
        try:
            out = subprocess.run([self.bin, "--version"], capture_output=True, text=True, timeout=30,
                                 env=self.env()).stdout
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [f"读不到 claude 版本：{exc}"]
        version = parse_version(out)
        if not self.cfg.get("allow_unverified_version"):
            ok = version and version[:2] == VERIFIED_VERSION[:2] and version >= VERIFIED_VERSION
            if not ok:
                problems.append(
                    f"claude 版本 {out.strip() or '未知'} 不在已验证范围"
                    f"（{'.'.join(map(str, VERIFIED_VERSION[:2]))}.x，≥ {'.'.join(map(str, VERIFIED_VERSION))}）；"
                    "只读隔离参数需要重新实测。确认后可在配置里给这个执行方加 \"allow_unverified_version\": true")
        for path in MANAGED_PATHS.get(sys.platform, []):
            if os.path.exists(path):
                problems.append(f"发现 Claude 托管配置 {path}：托管 hooks / MCP 不受隔离参数控制，不启用 Claude 执行方")
        return problems

    def build_cmd(self, req: RoundRequest):
        with open(req.schema_path, encoding="utf-8") as fh:
            schema_text = json.dumps(json.load(fh), ensure_ascii=False)
        cmd = [
            self.bin, "-p",
            "--output-format", "stream-json", "--verbose",
            "--safe-mode",
            "--setting-sources", "",
            "--strict-mcp-config",
            "--tools", READ_TOOLS,
            "--allowedTools", READ_TOOLS,
            "--disallowedTools", "mcp__*",
            "--permission-mode", "dontAsk",
            "--json-schema", schema_text,
        ]
        if req.model:
            cmd += ["--model", req.model]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.native_session_id:
            cmd += ["--resume", req.native_session_id]
        return cmd

    def env(self):
        env = self.base_env()
        node = self.cfg.get("node_bin")   # 原生安装的 claude 不需要；npm 版启动器才需要
        if node:
            env["PATH"] = os.pathsep.join([os.path.dirname(node), env.get("PATH", "")])
        return env

    def run_round(self, req: RoundRequest) -> RoundResult:
        results = []

        def on_event(event, run):
            if not isinstance(event, dict):
                return True
            sid = event.get("session_id")
            if sid and not run.session(sid, event.get("type")):
                return False
            kind = event.get("type")
            if kind == "result":
                results.append(event)
                if event.get("is_error") or event.get("subtype") != "success":
                    run.diag.append({k: event.get(k) for k in ("type", "subtype", "is_error", "result", "errors")})
            elif kind == "system" and event.get("subtype") in ("permission_denied", "error"):
                run.diag.append({k: event.get(k) for k in ("type", "subtype", "tool_name", "message")})
            return True

        run = run_stream(req, self.build_cmd(req), self.env(), on_event)
        completed = False
        if len(results) > 1:
            run.diag.append({"type": "bridge", "message": f"收到 {len(results)} 条 result 事件，结果不可信"})
        elif results and not run.error:
            r = results[0]
            completed = (r.get("subtype") == "success" and r.get("is_error") is False
                         and isinstance(r.get("structured_output"), dict))
            if completed:
                with open(req.reply_tmp, "w", encoding="utf-8") as fh:
                    json.dump(r["structured_output"], fh, ensure_ascii=False)
            elif not r.get("is_error"):
                run.diag.append({"type": "bridge", "message": "result 里没有结构化输出（structured_output）"})
        return RoundResult(
            exit_code=run.exit_code,
            timed_out=run.reported_timeout,
            native_session_id=run.sid,
            completed=completed,
            diagnostics=run.diag,
            error=run.error,
            session_conflict=run.conflict,
        )
