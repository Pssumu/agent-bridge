"""Codex CLI adapter（已在 codex-cli 0.172.0 上核对参数）。

要点（来自 codex-studio 两轮审核）：
- -s / -C 属于外层 exec，必须写在 resume 前面；每轮都显式写，不依赖继承。
- 请求经 stdin（参数 "-"）传入；schema、输出路径用绝对路径。
- stdout 是 JSONL 事件流：thread.started 带 thread_id；turn.completed 表示本轮结束。
"""

import json
import os
import re
import subprocess
import sys

from ..errors import BridgeError
from .base import Adapter, RoundRequest, RoundResult, WritePrep
from .runner import run_stream
from .spec import AdapterSpec, TaskSpec, VersionPolicy


# sandbox-exec 的位置、退出码和测试替换规则与写入保护共用（见 seatbelt.py）
from ..seatbelt import (SANDBOX_APPLY_FAILED, SANDBOX_EXEC, SANDBOX_EXEC_EXIT, TEST_SANDBOX_ENV,  # noqa: E402,F401
                        sandbox_exec_path)


def probe_nested_sandbox():
    """macOS 上试套一层最宽松的 Seatbelt，确认 Codex 执行方自己的只读沙箱能套上。

    实测（2026-11，codex-cli 0.172）：外层是任何非全放行的 Seatbelt 配置（Codex workspace-write、
    dsh 默认沙箱等）时，再套一层会以退出码 71 失败，stderr 是 “sandbox-exec: sandbox_apply: Operation not permitted”。
    这时 Codex 的每条命令都起不来，而它的 JSON 事件流里没有任何命令事件，只会在回复里转述报错——
    所以只能在派发前拦住。

    - 退出码 71 且 stderr 有 sandbox_apply → 确认是嵌套沙箱，blocking；
    - 其他失败（超时、不能执行、别的退出码）→ 原因不明，不拦，提醒“沙箱能力未验证”；
    - 非 macOS → 不检查。"""
    exe = sandbox_exec_path()
    testing = exe != SANDBOX_EXEC
    if sys.platform != "darwin" and not testing:
        return None
    if not os.path.exists(exe):
        return {"code": "sandbox_unverified", "blocking": False,
                "message": f"找不到 {exe}，无法预先确认 Codex 的只读沙箱可用"}
    try:
        p = subprocess.run([exe, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                           capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return {"code": "sandbox_unverified", "blocking": False,
                "message": "沙箱预检超时，无法确认 Codex 的只读沙箱可用"}
    except OSError as exc:
        return {"code": "sandbox_unverified", "blocking": False,
                "message": f"沙箱预检无法执行（{exc.strerror or exc}），无法确认 Codex 的只读沙箱可用"}
    stderr = (p.stderr or "").strip()
    if p.returncode == 0:
        return None
    if p.returncode == SANDBOX_EXEC_EXIT and SANDBOX_APPLY_FAILED in stderr:
        return {"code": "sandbox_unavailable", "blocking": True,
                "message": "当前命令跑在系统沙箱里，Codex 执行方的只读沙箱套不上去（嵌套 sandbox-exec 被拒绝）；"
                           "请让主窗口用不受沙箱限制的方式运行 agent-bridge（例如批准提升权限），或换别的执行方",
                "exit_code": p.returncode, "stderr": stderr[:300]}
    return {"code": "sandbox_unverified", "blocking": False,
            "message": f"沙箱预检失败（退出码 {p.returncode}），原因不明，无法确认 Codex 的只读沙箱可用",
            "exit_code": p.returncode, "stderr": stderr[:300]}


def codex_models():
    """setup 用：从 ~/.codex 读可选模型和默认值（不启动 codex）。"""
    import json
    import re
    home = os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))
    models, default_model, default_effort = [], None, None
    try:
        with open(os.path.join(home, "models_cache.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        for m in data.get("models", []) if isinstance(data, dict) else data:
            if not isinstance(m, dict) or m.get("visibility") == "hide":
                continue
            levels = m.get("supported_reasoning_levels") or []
            models.append({
                "model": m.get("slug"),
                "name": m.get("display_name"),
                "efforts": [lv.get("effort") if isinstance(lv, dict) else lv for lv in levels],
            })
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(home, "config.toml"), encoding="utf-8") as fh:
            text = fh.read()
        top = text.split("\n[", 1)[0]
        mm = re.search(r'^model\s*=\s*"([^"]+)"', top, re.M)
        me = re.search(r'^model_reasoning_effort\s*=\s*"([^"]+)"', top, re.M)
        default_model = mm.group(1) if mm else None
        default_effort = me.group(1) if me else None
    except OSError:
        pass
    return models, default_model, default_effort


WRITE_FEATURES_OFF = ("features.plugins=false", "features.apps=false", "features.hooks=false")

# 只读审核和写入任务共用的隔离参数（0.6.0 V0.2，在 codex-cli 0.172.0 上核对）。每轮都显式写在 resume 前面，
# 不依赖用户配置或上一轮继承：
# - 网页搜索：本地会话默认是缓存搜索，用户配置还可能是 indexed / live → 一律 disabled；
# - 插件 / apps / hooks：插件里带浏览器、computer-use 等不受只读沙箱约束的工具；
# - skills：只关掉“自动列出的 skill 清单”和内置 skill，执行方读文件不受影响（需要时由主窗口随请求附带 SKILL.md）；
# - notify：用户配置的通知命令在每轮结束后于沙箱外执行 → 清空；
# - 浏览器 / computer-use / 生成图片 / 记忆：同样不在只读沙箱里，一并关闭；
# - 遥测：OpenTelemetry 的日志 / trace / metrics 导出和使用统计都关掉，审核内容不经它们外发
#   （0.172 会校验这几个键的类型，写错会启动失败，说明键名是它认的）。
ISOLATION_OFF = WRITE_FEATURES_OFF + (
    'web_search="disabled"',
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    "notify=[]",
    "features.memories=false",
    "features.browser_use=false",
    "features.computer_use=false",
    "features.image_generation=false",
    'otel.exporter="none"',
    'otel.trace_exporter="none"',
    'otel.metrics_exporter="none"',
    "analytics.enabled=false",
)
# 管理员下发的托管配置层（requirements.toml 的限制、托管 config、MDM）优先级高于 -c，可以强制打开上面关掉的能力。
# 本地发现任意一个就拒绝只读审核和写入任务；服务器下发的 cloud requirements 本地检测不到（见 references/hosts.md）。
MANAGED_PATHS = {
    "darwin": ["/etc/codex/requirements.toml", "/etc/codex/managed_config.toml",
               "/Library/Managed Preferences/com.openai.codex.plist",
               "/Library/Managed Preferences/{user}/com.openai.codex.plist"],
    "linux": ["/etc/codex/requirements.toml", "/etc/codex/managed_config.toml"],
}


def managed_config_found():
    """存在（或检查不了）的托管配置。用户名取系统账户，不信环境变量 USER；lstat 区分“不存在”和“检查不了”，
    后者也算发现（确认不了就拒绝）。"""
    import pwd
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return ["（查不到当前系统账户，检查不了按用户的托管配置）"]
    found = []
    for pattern in MANAGED_PATHS.get(sys.platform, []):
        path = pattern.format(user=user)
        try:
            os.lstat(path)
            found.append(path)
        except FileNotFoundError:
            continue
        except OSError:
            found.append(f"{path}（检查不了）")
    return found
# --ignore-rules：不加载用户和项目的 execpolicy .rules（其中 decision="allow" 的规则可以预先放行沙箱外执行）
ISOLATION_FLAGS = ("--ignore-rules",)


def isolation_args():
    """-c 形式的关闭参数（codex 顶层和 exec 都认；ISOLATION_FLAGS 只有 exec 认，由 build_cmd 另加）。"""
    args = []
    for flag in ISOLATION_OFF:
        args += ["-c", flag]
    return args


def describe_isolation(servers):
    """记进这一轮和 accepted 回执。`verified` 是派发前用同一组参数复查过的；其余是本轮显式传给 codex 的覆盖
    （`requested`），codex 不提供本地读出它们生效值的办法，由验收探针按版本实测（tests/probe_review_isolation.py）。"""
    return {"web_search": "disabled", "plugins": "disabled", "apps": "disabled", "hooks": "disabled",
            "skills": "not_listed", "notify": "cleared", "exec_rules": "ignored", "telemetry": "disabled",
            "mcp_servers_disabled": list(servers),
            "verified": ["mcp_servers", "no_managed_config"],
            "requested": ["web_search", "plugins", "apps", "hooks", "skills", "notify", "exec_rules", "telemetry"]}
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def toml_string(text):
    """TOML 基本字符串（JSON 字符串转义与之兼容；控制字符会被转义）。"""
    return json.dumps(text, ensure_ascii=False)


def toml_key(name):
    """MCP 服务器名作 TOML 键：裸键能表示就用裸键，否则加引号（名字里带点时点路径会指错，所以用内联表）。"""
    return name if _BARE_KEY.match(name) else toml_string(name)


def mentions_sandbox_failure(event):
    """执行方在回复文字里转述了沙箱报错：只是迹象（模型可能在引用文件内容），不据此判失败。"""
    item = event.get("item") if isinstance(event, dict) else None
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return False
    text = item.get("text")
    return isinstance(text, str) and SANDBOX_APPLY_FAILED in text


class CodexAdapter(Adapter):
    implement_commands = True   # 命令在 codex 自带的 workspace-write 沙箱里：不能联网，只能写批准的目录
    spec = AdapterSpec(
        id="codex", agent="codex", bin_names=("codex",),
        tasks={"review": TaskSpec("sandbox", "-s read-only -c approval_policy=never，--ignore-rules，关网页搜索 / 插件 / apps / "
                                             "hooks / skill 清单 / notify / 遥测，内联表禁用全部 MCP（每轮都显式写，派发前复查）；有托管配置时拒绝"),
               # 0.5.0 暂停（用户选方案 C，2026-11-28）：codex 0.172 自带的 workspace-write 只保护项目顶层 .git，
               # 子目录仓库和项目内的 hooks 目录（如 .husky/）实测都能写，而且它能执行命令（git init 后写 hooks）。
               # 下面的启动参数和 MCP 关闭逻辑保留并有测试，等能在运行时禁止写 git 元数据的后端验收后再开放。
               "implement": TaskSpec("sandbox",
                                     "（0.5.0 暂停）-s workspace-write -C <project>，writable_roots 只放本轮 tmp，"
                                     "排除 TMPDIR 和 /tmp，关网络；关插件 / apps / hooks，内联表禁用全部 MCP（派发前复查）",
                                     write_guard=None)},
        reply_protocol="enforced_schema",
        # 低于 0.172.0（参数核对过的版本）拒绝，覆盖也放行不了；更新的发行线放行并提醒：
        # 只读来自 OS 沙箱，派发前还有嵌套沙箱预检（仅 macOS）
        version_policy=VersionPolicy(floors=("0.172.0",), newer="warn", override=False),
    )

    @classmethod
    def detect_models(cls, bin_path):
        return codex_models()

    def check(self):
        problems = []
        if not self.bin or not os.access(self.bin, os.X_OK):
            problems.append(f"codex 不可执行：{self.bin}")
        node = self.node_bin()
        if self.cfg.get("path_prepend") and not node:
            problems.append("旧版配置里的 node 目录已失效，请重新 setup")
        if node and not os.access(node, os.X_OK):
            problems.append(f"codex 依赖的 node 不可执行：{node}（请重新 setup）")
        return problems

    def preflight(self):
        return probe_nested_sandbox()

    # ------------------------------------------------------------------ 隔离

    def _mcp_servers(self, extra, cwd, code, what):
        """用派发时的同一组参数、在项目目录里（项目层配置也算）读出生效的 MCP 服务器 [(名字, 是否启用)]。
        读不出 → code（写入任务 write_guard_unavailable，只读审核 review_isolation_unavailable）。"""
        try:
            p = subprocess.run([self.bin, *extra, "mcp", "list", "--json"], capture_output=True, text=True,
                               timeout=60, env=self.env(), stdin=subprocess.DEVNULL, cwd=cwd)
            data = json.loads(p.stdout) if p.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            data = None
        if not isinstance(data, list) or not all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in data):
            raise BridgeError(code, f"读不出 codex 生效的 MCP 配置，确认不了它们都已关闭，不派发{what}",
                              worker=self.name)
        return [(x["name"], x.get("enabled") is not False) for x in data]

    def _isolate(self, cwd, code, what):
        """关掉 ISOLATION_OFF 列出的能力之后读出生效的 MCP，用 TOML 内联表全部禁用（保留字面服务器名），
        再用同一组参数复查一次都已禁用；任何一步确认不了就拒绝。返回 (参数, 被禁用的服务器名)。"""
        managed = managed_config_found()
        if managed:
            raise BridgeError(code, f"发现 Codex 托管配置，托管层优先于桥接层的关闭参数，不派发{what}",
                              worker=self.name, managed=managed)
        extra = isolation_args()
        names = [name for name, _enabled in self._mcp_servers(extra, cwd, code, what)]
        if names:
            extra += ["-c", "mcp_servers={" + ",".join(f"{toml_key(n)}={{enabled=false}}" for n in names) + "}"]
            still = [name for name, enabled in self._mcp_servers(extra, cwd, code, what) if enabled]
            if still:
                raise BridgeError(code, f"codex 还有 MCP 服务器关不掉，不派发{what}", worker=self.name, servers=still)
        return extra, names

    def prepare_review(self, project_dir):
        """只读审核（0.6.0 V0.2）：与写入任务相同的关闭逻辑，每轮重新确认；关不掉就报告该组合不可用、不派发。"""
        extra, names = self._isolate(project_dir, "review_isolation_unavailable", "只读审核")
        self._review_args = extra
        from .base import ReviewPrep
        return ReviewPrep(isolation=describe_isolation(names))

    # ------------------------------------------------------------------ 写入任务

    def prepare_write(self, data_dir, model, scope):
        """写入任务：同一套关闭逻辑（见 _isolate），再加 workspace-write 的写入范围参数。"""
        extra, _names = self._isolate(scope.get("project"), "write_guard_unavailable", "写入任务")
        self._write_args = [
            "-s", "workspace-write",
            "-c", f"sandbox_workspace_write.writable_roots=[{toml_string(scope['tmp'])}]",   # 只放本轮 tmp（整体替换）
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "-c", "sandbox_workspace_write.network_access=false",
            *extra,
        ]
        return WritePrep()

    def build_cmd(self, req: RoundRequest):
        if req.task == "implement":
            mode = getattr(self, "_write_args", None)
            if not mode:
                raise RuntimeError("写入任务没有经过 prepare_write")
        else:
            extra = getattr(self, "_review_args", None)
            if not extra:
                raise RuntimeError("只读审核没有经过 prepare_review")
            mode = ["-s", "read-only", *extra]
        cmd = [
            self.bin, "exec",
            *ISOLATION_FLAGS,
            *mode,
            "-C", req.project_dir,
            "-c", 'approval_policy="never"',
            "-c", 'approvals_reviewer="user"',
            "--skip-git-repo-check",
        ]
        if req.model:
            cmd += ["-m", req.model]
        if req.effort:
            cmd += ["-c", f'model_reasoning_effort="{req.effort}"']
        tail = ["--json", "--output-schema", req.schema_path, "-o", req.reply_tmp]
        if req.native_session_id:
            cmd += ["resume", *tail, req.native_session_id, "-"]
        else:
            cmd += [*tail, "-"]
        return cmd

    def node_bin(self):
        node = self.cfg.get("node_bin")
        if not node:  # 兼容 0.1.0 早期配置：只存了 path_prepend 目录
            for d in self.cfg.get("path_prepend") or []:
                cand = os.path.join(d, "node")
                if os.access(cand, os.X_OK):
                    return cand
        return node

    def env(self):
        env = self.base_env()
        node = self.node_bin()
        extra = [os.path.dirname(node)] if node else []
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
        return env

    env_for_version = env

    def run_round(self, req: RoundRequest) -> RoundResult:
        state = {"completed": False, "warnings": []}

        def on_event(event, run):
            kind = event.get("type")
            if kind == "thread.started" and event.get("thread_id"):
                if not run.session(event["thread_id"], kind):
                    return False
            elif kind == "turn.completed":
                state["completed"] = True
            elif kind == "item.completed" and mentions_sandbox_failure(event) and not state["warnings"]:
                state["warnings"].append(
                    "Codex 在回复里提到 sandbox_apply 被拒绝：它的命令可能没能执行（只读沙箱没套上），"
                    "结论可能不完整；请把这一点告诉用户")
            elif kind in ("turn.failed", "error"):
                run.diag.append(event)
            return True

        run = run_stream(req, self.build_cmd(req), self.env(), on_event)
        return run.result(completed=state["completed"], warnings=state["warnings"])
