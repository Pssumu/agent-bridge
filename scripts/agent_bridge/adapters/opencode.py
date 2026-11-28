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
# 桥接层控制的配置目录（XDG_CONFIG_HOME）：执行方不可写；里面只能有桥接层放的 opencode/opencode.jsonc（固定内容）。
# opencode 启动时要求 <XDG_CONFIG_HOME>/opencode/ 存在（不存在就去 mkdir，沙箱里会失败）
BRIDGE_CONFIG_DIR = "bridge-config"
BRIDGE_CONFIG_FILES = {   # opencode 1.19.6 启动时会去写这两个文件（已存在且内容一样就不写），由桥接层预先放好
    "opencode.jsonc": '{\n  "$schema": "https://opencode.ai/config.json"\n}',
    ".gitignore": "node_modules\npackage.json\npackage-lock.json\nbun.lock\n.gitignore",
}
STATE_PRECREATE = ("data/opencode/log", "state/opencode", "cache/opencode/bin", "config", "db",
                   BRIDGE_CONFIG_DIR + "/opencode")
WRITE_ENV_FLAGS = {
    "OPENCODE_DISABLE_MODELS_FETCH": "1",    # 否则先连 models.opencode.ai 并一直重试
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
    "OPENCODE_PURE": "1",                    # 不加载外部插件
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",  # 不读项目里的 opencode 配置和 .opencode
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",     # 不读 ~/.claude 的配置、提示和 skills
    "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
}


# 写入任务实测验收过的 (opencode 版本, CPU 架构)：最小权限清单只在这些组合上测过；别的组合（含更新的版本）写入一律拒绝，
# allow_unverified_version 也放行不了（它只管只读任务的版本门槛）
IMPLEMENT_VERIFIED = {("1.19.6", "arm64")}
# opencode 1.19.6 会读的系统托管配置（桥接层隔离不了）：存在就拒绝写入任务
MANAGED_CONFIG = ("/Library/Application Support/opencode",
                  "/Library/Managed Preferences/{user}/ai.opencode.managed.plist",
                  "/Library/Managed Preferences/ai.opencode.managed.plist")


def _unavailable(message, **details):
    return BridgeError("write_guard_unavailable", message, **details)


def _managed_config():
    """存在（或检查不了）的系统托管配置。用户名取系统账户（不信环境变量 USER）。"""
    import pwd
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return ["（查不到当前系统账户，检查不了托管配置）"]
    found = []
    for pattern in MANAGED_CONFIG:
        path = pattern.format(user=user)
        try:
            os.lstat(path)
            found.append(path)
        except FileNotFoundError:
            continue
        except OSError:
            found.append(f"{path}（检查不了）")
    return found


def _safe_dirs(base, rel_parts):
    """在 base（已校验的真实目录）下逐级确认 / 创建目录：已存在的必须是本用户拥有的真实目录（不是链接），
    不存在的以 0700 创建。任何一级不对都拒绝，什么都不在外面写。返回最终路径。"""
    path = base
    for part in rel_parts:
        path = os.path.join(path, part)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            try:
                os.mkdir(path, 0o700)
            except OSError as exc:
                raise _unavailable(f"建不了 opencode 的专用状态目录：{path}（{exc.strerror}）", path=path) from None
            continue
        except OSError as exc:
            raise _unavailable(f"读不到 opencode 的专用状态目录：{path}（{exc.strerror}）", path=path) from None
        import stat as _stat
        if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise _unavailable(f"opencode 专用状态目录的这一级不是本用户的真实目录（可能被换成了链接）：{path}",
                               path=path)
    return path


def _state_dirs_ok(base, rel_parts):
    """_safe_dirs 的只读版本（doctor 用）：已存在的各级必须是本用户拥有的真实目录（不是链接），不建任何东西。
    返回问题说明，没问题返回 None。"""
    import stat as _stat
    path = base
    for part in rel_parts:
        path = os.path.join(path, part)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return f"读不到专用状态目录 {path}（{exc.strerror}）"
        if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return f"专用状态目录的这一级不是本用户的真实目录（可能是链接）：{path}"
    return None


def _check_bridge_config(bridge_config):
    """桥接层的配置目录只能是：opencode/ 下内容固定的几个文件（BRIDGE_CONFIG_FILES，没有就写上）。别的东西一律
    拒绝：执行方写不了这里，出现别的内容说明被人动过，桥接层不认未验收的配置（插件、MCP 等）。"""
    import stat as _stat
    extra = [n for n in os.listdir(bridge_config) if n != "opencode"]
    inner = os.path.join(bridge_config, "opencode")
    extra += [f"opencode/{n}" for n in os.listdir(inner) if n not in BRIDGE_CONFIG_FILES]
    missing = []
    for name, content in BRIDGE_CONFIG_FILES.items():
        target = os.path.join(inner, name)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            missing.append((target, content))
            continue
        # 先看类型和属主，再以不跟随链接、非阻塞的方式打开（同名放了 FIFO 也不会卡住），核对描述符身份、限长读取
        same = False
        if _stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
            try:
                fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    fst = os.fstat(fd)
                    if _stat.S_ISREG(fst.st_mode) and fst.st_ino == st.st_ino:
                        same = os.read(fd, 4096).decode("utf-8", "replace") == content
                finally:
                    os.close(fd)
            except OSError:
                same = False
        if not same:
            extra.append(f"opencode/{name}（不是本用户的普通文件，或内容不对）")
    if extra:
        raise _unavailable("opencode 专用配置目录里有桥接层没放的东西，不认未验收的配置，不派发",
                           path=bridge_config, entries=sorted(extra)[:10])
    for target, content in missing:
        with open(target, "x", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(target, 0o600)


def _auth_ok(path):
    """专用状态根里的登录文件：本用户的普通文件，JSON 里有 deepseek 的 API key（只看类型和是否为空，不读内容）。"""
    import stat as _stat
    try:
        st = os.lstat(path)
        if not _stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    entry = data.get("deepseek") if isinstance(data, dict) else None
    return isinstance(entry, dict) and entry.get("type") == "api" and isinstance(entry.get("key"), str) \
        and bool(entry["key"].strip())


def _install_ripgrep(dest):
    """把用户 opencode 缓存里的 ripgrep 装进专用状态根：源必须是可执行的普通文件；先写临时文件再原子替换。
    返回是否可用。dest 已存在时必须是本用户的普通可执行文件（不是链接），否则拒绝。"""
    import stat as _stat
    import tempfile
    try:
        st = os.lstat(dest)
        if _stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and os.access(dest, os.X_OK):
            return True
        raise _unavailable(f"专用状态目录里的 ripgrep 不是本用户的普通可执行文件：{dest}", path=dest)
    except FileNotFoundError:
        pass
    src = _ripgrep_source()
    if not src:
        return False
    real = os.path.realpath(src)
    if not os.path.isfile(real) or not os.access(real, os.X_OK):
        return False
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".rg-")
    try:
        with os.fdopen(fd, "wb") as out, open(real, "rb") as inp:
            shutil.copyfileobj(inp, out)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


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


def login_command(root, bin_path="opencode", node_bin=None):
    """让用户本人在终端运行的登录命令：用配置里的 opencode（不是 PATH 上随便哪个），路径都做 shell 引用。"""
    import shlex
    env = [f"XDG_{k}_HOME={shlex.quote(os.path.join(root, v))}"
           for k, v in (("DATA", "data"), ("CONFIG", "config"), ("CACHE", "cache"), ("STATE", "state"))]
    if node_bin:
        env.insert(0, f'PATH={shlex.quote(os.path.dirname(node_bin))}:"$PATH"')
    return " ".join(env + [shlex.quote(bin_path or "opencode"), "auth", "login", "-p", "deepseek"])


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
            # 认证只来自专用状态根的 auth.json：继承来的 *_API_KEY / *_API_TOKEN 也清掉
            env = {k: v for k, v in env.items() if not k.startswith("OPENCODE_")
                   and not k.endswith(("_API_KEY", "_API_TOKEN"))}
            env.update(write_env)
        else:
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(REVIEW_AGENT_CONFIG)
        return env

    def env_for_version(self):
        env = self.base_env()
        node = self.cfg.get("node_bin")   # opencode 1.19 是原生程序，一般为空；脚本版启动器才需要
        if node:
            env["PATH"] = os.pathsep.join([os.path.dirname(node), env.get("PATH", "")])
        return env

    def state_root_location(self, data_dir):
        """专用状态根的位置（桥接层在任何准备动作之前用它核对已登记的身份）。"""
        return state_root(data_dir)

    def write_status(self, data_dir):
        """doctor 用（在版本探测之后调用）：专用状态根的位置、是否已登录（只看登录文件的类型，不输出内容），
        以及现在就能确定的阻塞原因（平台、版本 / 架构、托管配置、登录）。不建任何目录。模型和可写目录的
        检查（provider、硬链接、git 元数据、沙箱预检）要到派发时才能做。"""
        import platform
        from .. import seatbelt
        root = state_root(data_dir)
        bad = _state_dirs_ok(os.path.realpath(data_dir), ["agent-state", "opencode", "data", "opencode"])
        out = {"state_root": root,
               "logged_in": bad is None and _auth_ok(os.path.join(root, "data", "opencode", "auth.json"))}
        blockers = [bad] if bad else []
        if not seatbelt.supported() or not os.path.exists(seatbelt.sandbox_exec_path()):
            blockers.append("这个平台没有 Seatbelt（写入任务只支持 macOS）")
        version = getattr(self.probe, "version", None)
        if (version, platform.machine()) not in IMPLEMENT_VERIFIED:
            blockers.append(f"opencode {version} / {platform.machine()} 没有通过写入验收（只验收了 "
                            f"{sorted(IMPLEMENT_VERIFIED)}）")
        if _managed_config():
            blockers.append("有 opencode 的系统托管配置（或检查不了）")
        if not out["logged_in"] and not bad:   # 目录结构不对时不给登录命令：照做可能把凭据写到链接指向的地方
            blockers.append("专用状态目录还没登录 DeepSeek")
            out["login_command"] = login_command(root, self.bin, self.cfg.get("node_bin"))
        out["blockers"] = blockers
        return out

    def prepare_write(self, data_dir, model, scope):
        """写入任务：确认版本 / 架构 / provider 已验收、没有托管配置、用户已在专用状态根登录，安全地预建状态目录、
        装好 ripgrep，返回可写的状态叶子、出站代理要放行的主机和状态根身份。任何一步不对都在 accepted 之前拒绝。"""
        import platform
        version = getattr(self.probe, "version", None)
        if (version, platform.machine()) not in IMPLEMENT_VERIFIED:
            raise _unavailable(f"opencode 的写入任务只在实测验收过的版本和平台上启用（{sorted(IMPLEMENT_VERIFIED)}），"
                               f"当前是 {version} / {platform.machine()}；只读审核不受影响", version=version,
                               machine=platform.machine())
        provider = model.split("/", 1)[0] if isinstance(model, str) and "/" in model else None
        hosts = PROVIDER_HOSTS.get(provider)
        if not hosts:
            raise _unavailable(f"opencode 的写入任务目前只验收了 DeepSeek（模型写成 deepseek/…），当前模型是 {model!r}；"
                               "请换用 deepseek/ 开头的模型，或改用只读审核", model=model,
                               verified=sorted(PROVIDER_HOSTS))
        managed = _managed_config()
        if managed:
            raise _unavailable("这台电脑上有 opencode 的系统托管配置（或检查不了），桥接层隔离不了它，不派发写入任务",
                               managed=managed)
        base = os.path.realpath(data_dir)
        root = _safe_dirs(base, ["agent-state", "opencode"])
        for rel in STATE_PRECREATE:
            _safe_dirs(root, rel.split("/"))
        bridge_config = os.path.join(root, BRIDGE_CONFIG_DIR)
        _check_bridge_config(bridge_config)
        for path in (os.path.dirname(root), root):
            os.chmod(path, 0o700)
        if not _auth_ok(os.path.join(root, "data", "opencode", "auth.json")):
            raise BridgeError("opencode_login_required",
                              "opencode 的写入任务在专用状态目录里运行，那里还没有登录 DeepSeek（或登录文件不对）。请让用户本人"
                              "在终端运行下面的命令并按提示粘贴 DeepSeek API key（不要代填密钥）", command=login_command(root, self.bin, self.cfg.get("node_bin")),
                              state_root=root)
        warnings = []
        if not _install_ripgrep(os.path.join(root, "cache", "opencode", "bin", "rg")):
            warnings.append("[ripgrep_missing] 专用状态目录里没有 ripgrep，opencode 的 glob / grep 工具用不了"
                            "（它会尝试从 github.com 下载，被出站代理拒绝）；读写文件不受影响")
        self._write_env = dict(WRITE_ENV_FLAGS,
                               XDG_DATA_HOME=os.path.join(root, "data"), XDG_CONFIG_HOME=bridge_config,
                               XDG_CACHE_HOME=os.path.join(root, "cache"), XDG_STATE_HOME=os.path.join(root, "state"),
                               OPENCODE_DB=os.path.join(root, "db", "opencode.db"),
                               OPENCODE_CONFIG_CONTENT=json.dumps(implement_config()))
        st = os.stat(root)
        return WritePrep(state=[os.path.join(root, rel) for rel in STATE_WRITABLE],
                         guard_params={"egress_hosts": hosts}, warnings=warnings,
                         state_root={"path": root, "dev": st.st_dev, "ino": st.st_ino})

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
