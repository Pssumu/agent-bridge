"""agent 身份：判断“是不是派给自己”、续接时执行方有没有换实现。

- 执行方的规范 agent 来自注册表（adapter 的 spec.agent）：codex → codex、claude → claude、dsh → deepseek、
  opencode → opencode。配置里可以写 agent，但必须和 adapter 的注册值一致，不能靠改配置绕过检查。
  旧配置没有这个字段：在内存里按 adapter 推断，不回写。
- 主窗口名用于归属和绑定；已知主窗口（hosts.HOSTS）另有 agent 字段参与身份比较。
- “自己”= 同一个 agent 程序（实际启动的程序），不是同一个模型：OpenCode 里选 Kimi 模型，程序仍是 opencode。
- 未知主窗口（不在 hosts.HOSTS 里）没有可靠的 agent 字段：主窗口名和执行方的 adapter 名、执行方名、
  规范 agent 名任一相同，都按“派给自己”拒绝（--host dsh / --host deepseek 派 dsh 都会被拦）。
"""

from .adapters import spec_of
from .errors import BridgeError
from .hosts import HOSTS


def worker_agent(wcfg, worker=None):
    """执行方的规范 agent。adapter 未知时返回 None（之后 get_adapter 会报 unknown_adapter）。"""
    spec = spec_of(wcfg.get("adapter"))
    if not spec:
        return None
    declared = wcfg.get("agent")
    if declared not in (None, "") and declared != spec.agent:
        raise BridgeError("bad_config", f"执行方 {worker or '?'} 的 agent 写的是 {declared}，"
                          f"但 adapter {spec.id} 实际启动的是 {spec.agent}；请重新 setup 或删掉这个字段",
                          worker=worker, agent=declared, expected=spec.agent)
    return spec.agent


def host_agent(host):
    return (HOSTS.get(host) or {}).get("agent")


def is_self(host, wcfg, worker=None):
    if not host:
        return False
    agent = host_agent(host)
    if agent:
        return worker_agent(wcfg, worker) == agent
    names = {wcfg.get("adapter"), worker, worker_agent(wcfg, worker)} - {None, ""}
    return host in names


def check_not_self(host, worker, wcfg):
    if is_self(host, wcfg, worker):
        raise BridgeError("self_dispatch", f"执行方 {worker} 和主窗口 {host} 是同一个 agent，不能派给自己；"
                          "请用 --worker 指定别的执行方", worker=worker, host=host,
                          agent=worker_agent(wcfg, worker))
