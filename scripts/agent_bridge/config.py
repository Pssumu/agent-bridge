"""配置定位与加载。

配置文件：$AGENT_BRIDGE_CONFIG → $XDG_CONFIG_HOME/agent-bridge/config.json → ~/.config/agent-bridge/config.json
数据目录：--data-dir → $AGENT_BRIDGE_HOME → 配置里的 data_dir（相对路径以配置文件所在目录为基准）→ ~/.agent-bridge
"""

import copy
import os

from .errors import BridgeError
from .fsutil import atomic_write_json, expand, read_json
from .hosts import check_name

CONFIG_VERSION = 1
SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
DEFAULT_DATA_DIR = "~/.agent-bridge"

DEFAULTS = {
    "version": CONFIG_VERSION,
    "data_dir": DEFAULT_DATA_DIR,
    "main_agents": ["claude"],
    "default_worker": None,
    "default_worker_by_host": {},   # 可选：按主窗口设置默认执行方，如 {"claude": "codex", "codex": "claude"}
    "workers": {},
    "timeout_minutes": 20,
    "recent_hours": 12,
    "cleanup": {"mode": "manual", "keep_days": None},
    "pandoc_bin": None,
    "track_changes": "all",
    "language": "简体中文",
}


def config_path():
    explicit = os.environ.get("AGENT_BRIDGE_CONFIG")
    if explicit:
        return expand(explicit)
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return expand(os.path.join(base, "agent-bridge", "config.json"))


def load_config(required=True):
    path = config_path()
    raw = read_json(path)
    if raw is None:
        if required:
            raise BridgeError(
                "not_configured",
                "agent-bridge 还没有配置，请先完成首次部署（agent-bridge setup）",
                config_path=path,
            )
        return None
    cfg = copy.deepcopy(DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if k != "cleanup"})
    cfg["cleanup"].update(raw.get("cleanup") or {})
    cfg["_path"] = path
    return cfg


def save_config(cfg, path=None):
    path = path or cfg.get("_path") or config_path()
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    atomic_write_json(path, data)
    return path


def resolve_data_dir(cli_value=None, cfg=None):
    if cli_value:
        return expand(cli_value)
    env = os.environ.get("AGENT_BRIDGE_HOME")
    if env:
        return expand(env)
    if cfg and cfg.get("data_dir"):
        base = os.path.dirname(cfg.get("_path") or config_path())
        return expand(cfg["data_dir"], base=base)
    return expand(DEFAULT_DATA_DIR)


def worker_config(cfg, name=None, host=None):
    """执行方解析顺序：显式 --worker > default_worker_by_host[主窗口] > 全局 default_worker。"""
    by_host = cfg.get("default_worker_by_host") or {}
    name = name or (by_host.get(host) if host and isinstance(by_host, dict) else None) \
        or cfg.get("default_worker")
    if not name:
        raise BridgeError("no_worker", "没有指定执行方，配置里也没有默认执行方")
    check_name(name, "执行方")   # 执行方名会拼进绑定键，不能含 : #
    wcfg = (cfg.get("workers") or {}).get(name)
    if not wcfg:
        raise BridgeError(
            "unknown_worker", f"配置里没有执行方 {name}", available=sorted(cfg.get("workers") or {})
        )
    return name, wcfg


def check_not_self(host, worker, wcfg):
    """执行方和主窗口是同一个 agent 时拒绝。按 adapter 身份比较，别名（如 deepseek → opencode）也能识别。"""
    if host and wcfg.get("adapter") == host:
        raise BridgeError("self_dispatch", f"执行方 {worker} 和主窗口 {host} 是同一个 agent，不能派给自己；"
                          "请用 --worker 指定别的执行方", worker=worker, host=host)


def skill_file(*parts):
    return os.path.join(SKILL_ROOT, *parts)
