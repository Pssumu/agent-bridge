"""主窗口（宿主）：解析当前宿主、判定 run 归属、清理子进程环境里的宿主标记。

- 宿主只按显式信息确定：--host > 环境变量 AGENT_BRIDGE_HOST > 默认 claude。
  不根据 CLAUDECODE / CODEX_THREAD_ID 之类变量是否存在来推断：嵌套调用时两套标记会同时出现。
- run 归属由 run_owner 统一判定，resume / find / list / recent_runs 共用；它只用调用方传入的数据，不自己加锁。
"""

import os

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


def resolve_host(explicit=None):
    host = (explicit or os.environ.get("AGENT_BRIDGE_HOST") or DEFAULT_HOST).strip()
    return host or DEFAULT_HOST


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
    """run_id → 指向它的绑定键的宿主前缀集合。"""
    index = {}
    for bkey, value in (bindings or {}).items():
        run_id = (value or {}).get("run_id")
        host = key_host(bkey)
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
