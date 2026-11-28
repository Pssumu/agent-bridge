"""OpenCode CLI adapter（DeepSeek 等模型通过 OpenCode 接入；已在 opencode 1.19.6 上核对）。

要点：
- `opencode run --format json`：stdout 是 JSONL 事件，每个事件带 sessionID；
  文本在 type=text 的 part.text；一轮正常结束是最后一个 step_finish 的 part.reason == "stop"。
- 请求经 stdin 传入；续接用 `--session <id>`；推理强度用 `--variant`（如 low / high / max）。
- 只读：通过 OPENCODE_CONFIG_CONTENT 注入一个临时 agent `bridge-review`，
  权限默认全部拒绝，只放开 read / grep / glob / list 和读取项目外文件（external_directory）。
  OpenCode 没有系统级沙箱，靠的是工具权限；bash、编辑、联网、子任务都被拒绝。
- OpenCode 不强制 JSON schema：由桥接层把 schema 写进提示，回复里取出 JSON 后再校验。
- 写入（0.5.0 起）：桥接层外层套严格 Seatbelt（write_guard="seatbelt"）。opencode 在专用状态根
  `<数据目录>/agent-state/opencode/` 里运行（四个 XDG 根 + OPENCODE_DB 指过去），用户本人在那里用
  DeepSeek API key 登录一次；网络只经本轮出站代理到达该 provider 的 API 主机。最小清单按 1.19.6 实测
  （tests/fixtures/write-scope/opencode/1.19.6/minimal-evidence.json）：可写只有 db/ 和 data/opencode/log/，
  state/opencode/、cache/opencode/bin/rg 由桥接层预建；额外 sysctl 只要 hw.pagesize_compat；不放 mach 服务。
  bridge-implement 改为读不限（external_directory allow），写入由 Seatbelt 管；关闭快照（snapshot:false）。
"""

import copy
import json
import os
import shutil

from ..errors import BridgeError
from .base import Adapter, RoundRequest, RoundResult, WritePrep
from .runner import run_stream
from .spec import AdapterSpec, TaskSpec, VersionPolicy
from .textjson import extract_json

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


# 写入任务已验收的 provider（API key 登录）→ 出站代理放行的 API 主机。其他 provider 的写入任务拒绝。
PROVIDER_HOSTS = {"deepseek": ("api.deepseek.com",)}
WRITE_SYSCTLS = ("hw.pagesize_compat",)          # Bun 1.4.4 缺它启动即崩溃
STATE_WRITABLE = ("db", "data/opencode/log")     # 状态根下需要写的叶子
STATE_PRECREATE = ("data/opencode/log", "state/opencode", "cache/opencode/bin", "config", "db")
WRITE_ENV_FLAGS = {
    "OPENCODE_DISABLE_MODELS_FETCH": "1",    # 否则先连 models.opencode.ai 并一直重试
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
    "OPENCODE_PURE": "1",                    # 不加载外部插件
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",  # 不读项目里的 opencode 配置和 .opencode
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",     # 不读 ~/.claude 的配置、提示和 skills
    "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
}


def implement_config():
    """写入任务的 opencode 配置：bridge-implement 读不限（写入由 Seatbelt 管），关闭快照（git 项目里默认会写
    data/opencode/snapshot）。"""
    cfg = copy.deepcopy(REVIEW_AGENT_CONFIG)
    cfg["agent"][IMPLEMENT_AGENT]["permission"]["external_directory"] = "allow"
    cfg["agent"][IMPLEMENT_AGENT]["description"] = ("agent-bridge 写入任务：可以读任何文件，只能在批准的目录里写，"
                                                    "不能执行命令、不能联网")
    cfg["snapshot"] = False
    return cfg


def state_root(data_dir):
    return os.path.join(os.path.realpath(data_dir), "agent-state", "opencode")


def login_command(root):
    env = " ".join(f"XDG_{k}_HOME={root}/{v}" for k, v in (("DATA", "data"), ("CONFIG", "config"),
                                                           ("CACHE", "cache"), ("STATE", "state")))
    return f"{env} opencode auth login -p deepseek"


def _ripgrep_source():
    """用户平时的 opencode 缓存里的 ripgrep（glob / grep 工具要用；专用状态根里没有它就会去 github.com 下载）。"""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    cand = os.path.join(base, "opencode", "bin", "rg")
    return cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else None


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
               "implement": TaskSpec("sandbox",
                                     "外层严格 Seatbelt（只写批准的目录 + 专用状态根的 db/、log/）；bridge-implement "
                                     "读不限、bash/联网/子任务关闭；专用状态根 + 出站代理（只到 provider 的 API 主机）",
                                     write_guard="seatbelt", guard_params={"sysctls": WRITE_SYSCTLS})},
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
        write_env = getattr(self, "_write_env", None)
        if write_env:                       # 写入任务：专用状态根 + 写入配置（prepare_write 准备）
            # 继承来的 OPENCODE_*（如 OPENCODE_CONFIG、OPENCODE_CONFIG_DIR）可能把配置指到别处：一律清掉再设
            env = {k: v for k, v in env.items() if not k.startswith("OPENCODE_")}
            env.update(write_env)
        else:
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(REVIEW_AGENT_CONFIG)
        return env

    def prepare_write(self, data_dir, model, scope):
        """写入任务：确认 provider 已验收、用户已在专用状态根登录，预建状态目录、放好 ripgrep，
        返回可写的状态叶子和出站代理要放行的主机。"""
        provider = model.split("/", 1)[0] if isinstance(model, str) and "/" in model else None
        hosts = PROVIDER_HOSTS.get(provider)
        if not hosts:
            raise BridgeError("write_guard_unavailable",
                              f"opencode 的写入任务目前只验收了 DeepSeek（模型写成 deepseek/…），当前模型是 {model!r}；"
                              "请换用 deepseek/ 开头的模型，或改用只读审核", model=model,
                              verified=sorted(PROVIDER_HOSTS))
        root = state_root(data_dir)
        try:
            for rel in ("",) + STATE_PRECREATE:
                path = os.path.join(root, rel) if rel else root
                os.makedirs(path, mode=0o700, exist_ok=True)
            for parent in (os.path.dirname(root), root):
                os.chmod(parent, 0o700)
        except OSError as exc:
            raise BridgeError("write_guard_unavailable", f"建不了 opencode 的专用状态目录：{exc.filename}（{exc.strerror}）",
                              path=exc.filename) from None
        if not os.path.isfile(os.path.join(root, "data", "opencode", "auth.json")):
            raise BridgeError("opencode_login_required",
                              "opencode 的写入任务在专用状态目录里运行，那里还没有登录 DeepSeek。请让用户本人在终端运行下面的"
                              "命令并按提示粘贴 DeepSeek API key（不要代填密钥）", command=login_command(root),
                              state_root=root)
        warnings = []
        rg = os.path.join(root, "cache", "opencode", "bin", "rg")
        if not os.path.isfile(rg):
            src = _ripgrep_source()
            if src:
                try:
                    shutil.copy2(src, rg)
                except OSError:
                    src = None
            if not src:
                warnings.append("[ripgrep_missing] 专用状态目录里没有 ripgrep，opencode 的 glob / grep 工具用不了"
                                "（它会尝试从 github.com 下载，被出站代理拒绝）；读写文件不受影响")
        self._write_env = dict(WRITE_ENV_FLAGS,
                               XDG_DATA_HOME=os.path.join(root, "data"), XDG_CONFIG_HOME=os.path.join(root, "config"),
                               XDG_CACHE_HOME=os.path.join(root, "cache"), XDG_STATE_HOME=os.path.join(root, "state"),
                               OPENCODE_DB=os.path.join(root, "db", "opencode.db"),
                               OPENCODE_CONFIG_CONTENT=json.dumps(implement_config()))
        return WritePrep(state=[os.path.join(root, rel) for rel in STATE_WRITABLE],
                         guard_params={"egress_hosts": hosts}, warnings=warnings)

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
