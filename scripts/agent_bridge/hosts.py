"""主窗口（宿主）：解析当前宿主、判定 run 归属、清理子进程环境里的宿主标记。

- 宿主只按显式信息确定：--host > 环境变量 AGENT_BRIDGE_HOST > 默认 claude。
  不根据 CLAUDECODE / CODEX_THREAD_ID 之类变量是否存在来推断：嵌套调用时两套标记会同时出现。
  但两个显式来源都没有、环境里又有别的主窗口的标记时，不再默认 claude，而是报 host_required：
  默认 claude 会让漏写 --host 的 Codex 把任务派给另一个 Codex，记录还挂在 claude 名下。
- run 归属由 run_owner 统一判定，resume / find / list / recent_runs 共用；它只用调用方传入的数据，不自己加锁。
"""

import os
import re

from .errors import BridgeError

DEFAULT_HOST = "claude"

# 子进程（执行方）启动前要移除的宿主标记：只列明确的名字，不用通配。
# 认证、策略、代理、沙箱提示（如 CLAUDE_CODE_OAUTH_TOKEN、ANTHROPIC_*、OPENAI_*、CODEX_SANDBOX*）一律保留。
HOST_MARKERS = (
    "AGENT_BRIDGE_HOST",
    # Claude Code 宿主会话标记
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_HOST_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_PID",
    # Codex 宿主会话标记
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
)


# 主窗口注册表：只用于“发现矛盾”（detect），不用于推断宿主。
# markers 只列能说明“当前命令由这个主窗口发起”的变量；要清理的变量见上面的 HOST_MARKERS。
# agent：这个主窗口本身是哪个 agent 程序（判断“不派给自己”用，见 identity.py）。
HOSTS = {
    "claude": {"markers": ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"), "agent": "claude"},
    "codex": {"markers": ("CODEX_THREAD_ID", "CODEX_SESSION_ID"), "agent": "codex"},
}

# 主窗口名、执行方名：会拼进绑定键（host:会话#执行方#任务），不能含 : # 空白等分隔符。
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def valid_name(name):
    return isinstance(name, str) and bool(NAME_RE.fullmatch(name))


def check_name(name, what, code="bad_argument"):
    if not valid_name(name):
        raise BridgeError(code, f"{what}名字不合法：{name!r}（只能用字母、数字、. _ -，不能含 : # 空格）",
                          name=name)
    return name


def detect_hosts(env=None):
    """环境里有标记的主窗口（排序后的列表）。"""
    env = os.environ if env is None else env
    return sorted(h for h, spec in HOSTS.items() if any(env.get(m) for m in spec["markers"]))


def resolve_host(explicit=None, env=None):
    """返回 (host, source)。source: argument / env / default。

    没有 --host、也没有 AGENT_BRIDGE_HOST 时：
    - 环境里有 claude 以外主窗口的标记 → host_required（退出码 2，未派发）；
    - 否则默认 claude（兼容旧调用），调用方应在回执里加提醒。
    """
    env = os.environ if env is None else env
    if explicit and explicit.strip():
        return check_name(explicit.strip(), "主窗口"), "argument"
    from_env = (env.get("AGENT_BRIDGE_HOST") or "").strip()
    if from_env:
        return check_name(from_env, "主窗口（AGENT_BRIDGE_HOST）"), "env"
    others = [h for h in detect_hosts(env) if h != DEFAULT_HOST]
    if others:
        markers = sorted(m for h in others for m in HOSTS[h]["markers"] if env.get(m))
        raise BridgeError(
            "host_required",
            f"没有指定主窗口（--host），但环境里有 {'、'.join(others)} 的标记；"
            f"请显式加 --host（例如 --host {others[0]}），避免把任务派给自己或记到别的主窗口名下",
            detected=others, markers=markers)
    return DEFAULT_HOST, "default"


def default_host_warning(source):
    if source == "default":
        return ("没有指定 --host，按旧行为当作 claude；请在命令里显式加 --host"
                "（以后的版本可能不再默认）")
    return None


def child_env(extra_remove=()):
    env = os.environ.copy()
    for name in tuple(HOST_MARKERS) + tuple(extra_remove):
        env.pop(name, None)
    return env


def key_host(key):
    """绑定键或 host_session 的宿主前缀：'codex:abc#claude#review' → 'codex'。"""
    if not isinstance(key, str) or ":" not in key:
        return None
    return key.split(":", 1)[0] or None


def binding_hosts(bindings):
    """run_id → 指向它的绑定的宿主集合。新记录读值里的 host 字段，旧记录才解析键前缀。"""
    index = {}
    for bkey, value in (bindings or {}).items():
        run_id = (value or {}).get("run_id")
        host = (value or {}).get("host") or key_host(bkey)
        if run_id and host:
            index.setdefault(run_id, set()).add(host)
    return index


def run_owner(meta, bound_hosts=()):
    """判定 run 属于哪个主窗口。

    证据：meta.host（旧版按 --host 写入的记录值）、meta.host_session 的前缀、指向该 run 的绑定键前缀。
    - 全部一致 → 该宿主；
    - 只有 meta.host → 采用它（evidence 标明是记录值）；
    - 没有 meta.host、其他证据唯一 → 采用其他证据；
    - 没有任何证据 → host=None（归属不明）；
    - 证据冲突 → conflict=True，host=None。
    """
    recorded = meta.get("host") if isinstance(meta.get("host"), str) and meta.get("host") else None
    derived = set(bound_hosts or ())
    prefix = key_host(meta.get("host_session"))
    if prefix:
        derived.add(prefix)
    evidence = {"meta_host": recorded, "derived": sorted(derived)}
    if recorded:
        if derived - {recorded}:
            return {"host": None, "conflict": True, "evidence": evidence}
        return {"host": recorded, "conflict": False, "evidence": evidence,
                "source": "consistent" if derived else "recorded"}
    if len(derived) == 1:
        return {"host": next(iter(derived)), "conflict": False, "evidence": evidence, "source": "derived"}
    if derived:
        return {"host": None, "conflict": True, "evidence": evidence}
    return {"host": None, "conflict": False, "evidence": evidence}
