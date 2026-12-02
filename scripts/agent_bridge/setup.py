"""首次部署：探测环境 → 问用户（交互）或读参数（--non-interactive）→ 写配置。

之后运行时只读配置，不再探测。要改设置就再跑一次 setup。
"""

import os
import shutil
import sys

from . import capabilities
from .adapters import REGISTRY, REMOVED_ADAPTERS, SETUP_ALIASES, spec_of
from .adapters.versions import probe as probe_version
from .config import DEFAULTS, config_path, load_config, resolve_data_dir, save_config
from .errors import BridgeError, StorageError
from .fsutil import expand, probe_writable
from .hosts import HOSTS, child_env, check_name
from .identity import is_self, worker_agent

EXTRA_PATHS = ["~/.local/node/bin", "~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.npm-global/bin"]
# 执行方名字 → adapter 的默认映射（SETUP_ALIASES）来自各 adapter 的 spec.setup_aliases，
# 如 deepseek → dsh。只影响新加的执行方：已有配置里的执行方保留原来的 adapter。
KNOWN_HOSTS = tuple(HOSTS)


def _removed(name, adapter):
    return BridgeError("bad_config", f"执行方 {name} 的 adapter {adapter} 在 {REMOVED_ADAPTERS[adapter]} 移除了：要么加 "
                       f"--remove-worker {name} 把它删掉，要么保留这个名字、改绑到现有的 adapter（如 --workers {name} "
                       f"--adapter {name}=dsh --bin {name}=<路径>）", worker=name, adapter=adapter)


def model_prefix(name, adapter):
    """按“别名 + adapter”组合过滤模型列表：只有别名确实对应这个 adapter 时才生效，改绑的实例不套前缀。"""
    if SETUP_ALIASES.get(name) != adapter:
        return None
    return (spec_of(adapter).setup_aliases.get(name) or {}).get("model_prefix")


def _search_path():
    parts = os.environ.get("PATH", "").split(os.pathsep) + [os.path.expanduser(p) for p in EXTRA_PATHS]
    return os.pathsep.join(dict.fromkeys(p for p in parts if p))


def which(name):
    found = shutil.which(name, path=_search_path())
    return os.path.abspath(found) if found else None


def _needs_node(bin_path):
    try:
        with open(bin_path, "rb") as fh:
            return b"node" in fh.readline()
    except OSError:
        return False


def node_for(bin_path):
    """依赖 node 的启动器：返回它要用的 node 绝对路径（优先同目录）。不依赖返回 None。"""
    if not bin_path or not _needs_node(bin_path):
        return None
    real_dir = os.path.dirname(os.path.realpath(bin_path))
    for d in (os.path.dirname(bin_path), real_dir):
        cand = os.path.join(d, "node")
        if os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    return which("node")


def detect(models=True):
    """探测本机能当执行方的 agent（按注册表的 bin_names 和 known_locations），以及版本。
    models=False 时跳过模型发现。"""
    agents = {}
    for kind, cls in REGISTRY.items():
        spec = cls.spec
        path = next((p for p in (which(n) for n in spec.bin_names) if p), None) or \
            next((p for p in spec.known_locations if os.access(p, os.X_OK)), None)
        if not path:
            continue
        info = {"bin": path, "adapter_available": True, "agent": spec.agent, "node_bin": node_for(path)}
        env = child_env(getattr(cls, "extra_env_remove", ()))
        if info["node_bin"]:
            env["PATH"] = os.pathsep.join([os.path.dirname(info["node_bin"]), env.get("PATH", "")])
        p = probe_version(path, env, spec.version_policy)
        info["version"] = {"status": p.status, "version": p.version, "reason": p.reason or None,
                           "newer": p.newer}
        # 版本门槛（能不能派发）和能力证据（doctor 的能力说明）是两回事：证据只认验收时的确切版本
        entry = capabilities.REGISTRY.get(kind, {}).get("review") or {}
        info["capability_evidence"] = {"verified_on": entry.get("verified_on"),
                                       "platforms": list(entry.get("platforms") or ()),
                                       "arches": list(entry.get("arches") or ()),
                                       "current": capabilities.evidence_current(kind, p.version)}
        detector = getattr(cls, "detect_models", None)
        if models and detector:
            info["models"], info["default_model"], info["default_effort"] = detector(path)
        agents[kind] = info
    return {
        "config_path": config_path(),
        "existing_config": os.path.exists(config_path()),
        "default_data_dir": resolve_data_dir(None, None),
        "pandoc_bin": which("pandoc"),
        "python": sys.version.split()[0],
        "agents": agents,
        "workers_supported_now": sorted(REGISTRY),
        "worker_aliases": SETUP_ALIASES,
    }


def _kv(items, what):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise BridgeError("bad_argument", f"{what} 需要写成 名称=值：{item}")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _ask(prompt, default=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or (default or "")


def _host_defaults(cfg, explicit, interactive):
    """每个主窗口的默认执行方。没设置、且全局默认会派给自己时，自动选第一个不是自己的执行方。"""
    workers = cfg["workers"]
    by_host = {h: w for h, w in (cfg.get("default_worker_by_host") or {}).items() if w in workers}
    by_host.update(explicit)
    for host in cfg["main_agents"]:
        default = workers.get(cfg["default_worker"])
        if host not in by_host and default and is_self(host, default, cfg["default_worker"]):
            alt = next((n for n, w in workers.items() if not is_self(host, w, n)), None)
            if alt:
                by_host[host] = alt
        if interactive and len(cfg["main_agents"]) > 1:
            choice = _ask(f"主窗口 {host} 的默认执行方", by_host.get(host) or cfg["default_worker"])
            if choice and choice != cfg["default_worker"]:
                by_host[host] = choice
    for host, worker in by_host.items():
        if worker not in workers:
            raise BridgeError("bad_argument", f"主窗口 {host} 的默认执行方 {worker} 不在执行方列表里",
                              workers=sorted(workers))
        if is_self(host, workers[worker], worker):
            raise BridgeError("self_dispatch", f"主窗口 {host} 的默认执行方 {worker} 就是它自己")
    return by_host


def run(args):
    found = detect(models=not getattr(args, "no_models", False))
    if args.detect:
        return found
    existing = load_config(required=False)
    if existing and not args.force:
        raise BridgeError("already_configured", "已经有配置；要覆盖请加 --force（会按新参数重写）",
                          config_path=existing["_path"])

    cfg = {k: v for k, v in DEFAULTS.items()}
    cfg["cleanup"] = dict(DEFAULTS["cleanup"])
    if existing:
        cfg.update({k: v for k, v in existing.items() if not k.startswith("_")})

    interactive = not args.non_interactive
    bins, models, efforts, roles = _kv(args.bin, "--bin"), _kv(args.model, "--model"), \
        _kv(args.effort, "--effort"), _kv(args.role, "--role")
    explicit_adapters = _kv(getattr(args, "adapter", None), "--adapter")
    prev_workers = dict((existing or {}).get("workers") or {})
    for name in getattr(args, "remove_worker", None) or []:   # 用户明确要删的执行方（例如 0.6.1 移除的 opencode）
        if name not in prev_workers:
            raise BridgeError("bad_argument", f"配置里没有执行方 {name}，删不了", workers=sorted(prev_workers))
        if name in (args.workers or []):
            raise BridgeError("bad_argument", f"{name} 同时出现在 --workers 和 --remove-worker 里")
        prev_workers.pop(name)
        if cfg.get("default_worker") == name:
            if not args.default_worker:
                raise BridgeError("bad_argument", f"{name} 是默认执行方：删掉它时请用 --default-worker 指定新的默认执行方",
                                  workers=sorted(prev_workers))
            cfg["default_worker"] = None
        by_host = cfg.get("default_worker_by_host") or {}
        cfg["default_worker_by_host"] = {h: w for h, w in by_host.items() if w != name}   # 退回全局默认执行方

    if interactive:
        print("agent-bridge 首次部署（回车采用方括号里的默认值）\n")
        print("数据目录存放 agent 之间的全部通信记录（请求、回复、附件副本）。")
        print("提示：以 . 开头的文件夹（如 ~/.agent-bridge）在 Finder 里默认隐藏；"
              "想方便查看可以放在 ~/Documents/agent-bridge-data 这类位置。")
        cfg["data_dir"] = _ask("数据目录", args.data_dir or cfg.get("data_dir"))
        cfg["main_agents"] = [s.strip() for s in _ask(
            "主窗口 agent（逗号分隔）", ",".join(args.main_agents or cfg["main_agents"])).split(",") if s.strip()]
        aliases = "、".join(f"{k}（经 {v}）" for k, v in SETUP_ALIASES.items())
        print(f"本机探测到的 agent：{', '.join(found['agents']) or '无'}；"
              f"目前可当执行方的：{', '.join(REGISTRY)}，以及 {aliases}")
        existing_names = list(prev_workers)
        workers = [s.strip() for s in _ask(
            "执行方 agent（逗号分隔；没列出的已有执行方会保留）",
            ",".join(args.workers or existing_names or [w for w in REGISTRY if w in found["agents"]])
        ).split(",") if s.strip()]
    else:
        if not existing and not getattr(args, "data_dir", None):
            # 首次部署必须由用户决定数据目录，不能静默用默认值
            raise BridgeError(
                "data_dir_required",
                "首次部署请先问用户把数据目录（通信记录）放在哪里，再用 --data-dir 传入",
                default_suggestion=resolve_data_dir(None, None),
            )
        if getattr(args, "data_dir", None):
            cfg["data_dir"] = args.data_dir
        if args.main_agents:
            cfg["main_agents"] = args.main_agents
        workers = args.workers or list(prev_workers) or [w for w in REGISTRY if w in found["agents"]]

    # 已有执行方默认保留；列出的执行方以已有设置为默认值，只覆盖参数里明确给出的项
    for host in cfg["main_agents"]:
        check_name(host, "主窗口")
    for name in workers:
        check_name(name, "执行方")
    cfg["workers"] = {k: dict(v) for k, v in prev_workers.items()}
    for name in workers:
        prev = prev_workers.get(name, {})
        # 显式 --adapter > 已有配置 > 内置别名 > 同名 adapter：改了内置别名也不会悄悄换掉已有执行方的实现
        adapter = explicit_adapters.get(name) or prev.get("adapter") or SETUP_ALIASES.get(name) \
            or (name if name in REGISTRY else None)
        if adapter in REMOVED_ADAPTERS:
            raise _removed(name, adapter)
        if adapter not in REGISTRY:
            raise BridgeError("unsupported_worker", f"{name} 暂时不能当执行方",
                              supported=sorted(REGISTRY), aliases=SETUP_ALIASES)
        info = dict(found["agents"].get(adapter, {}))
        prefix = model_prefix(name, adapter)
        if prefix:
            info["models"] = [m for m in info.get("models", []) if m["model"].startswith(prefix)]
            if not (info.get("default_model") or "").startswith(prefix):
                info["default_model"] = info["models"][0]["model"] if info["models"] else None
        same = prev.get("adapter") == adapter   # adapter 变了就不沿用旧的路径和模型
        wcfg = dict(prev if same else {}, **{
            "adapter": adapter,
            "agent": spec_of(adapter).agent,   # 写规范值；改绑时以新 adapter 为准
            "bin": bins.get(name) or (prev.get("bin") if same else None) or info.get("bin"),
            "model": models.get(name, prev["model"] if same and "model" in prev else info.get("default_model")),
            "effort": efforts.get(name, prev["effort"] if same and "effort" in prev
                                  else info.get("default_effort")),
            "role_note": roles.get(name, prev.get("role_note", "") if same else ""),
        })
        if interactive:
            print(f"\n== {name}（adapter：{adapter}）==")
            if info.get("models"):
                print("可选模型：" + "；".join(f"{m['model']}（{'/'.join(filter(None, m['efforts']))}）"
                                          for m in info["models"]))
            wcfg["bin"] = _ask("可执行文件路径", wcfg["bin"])
            wcfg["model"] = _ask("默认模型（留空=用它自己的默认）", wcfg["model"]) or None
            wcfg["effort"] = _ask("默认推理强度（留空=用它自己的默认）", wcfg["effort"]) or None
            wcfg["role_note"] = _ask("分工说明（可空，例如：负责审核和部分计划）", wcfg["role_note"])
        if not wcfg["bin"]:
            raise BridgeError("worker_not_found", f"找不到 {name} 的可执行文件，请用 --bin {name}=<路径> 指定")
        wcfg["bin"] = expand(wcfg["bin"])
        if not os.access(wcfg["bin"], os.X_OK):
            raise BridgeError("worker_not_found", f"{name} 不可执行：{wcfg['bin']}")
        wcfg["node_bin"] = node_for(wcfg["bin"])  # 按最终选定的路径解析
        if _needs_node(wcfg["bin"]) and not wcfg["node_bin"]:
            raise BridgeError("node_missing", f"{name} 需要 node，但找不到")
        cfg["workers"][name] = wcfg
    if not cfg["workers"]:
        raise BridgeError("no_worker", "没有可用的执行方")
    for name, wcfg in cfg["workers"].items():   # 全部执行方（含没列出的已有执行方）都校验身份
        if wcfg.get("adapter") in REMOVED_ADAPTERS:
            raise _removed(name, wcfg["adapter"])
        if wcfg.get("adapter") not in REGISTRY:
            raise BridgeError("bad_config", f"执行方 {name} 的 adapter 不认识：{wcfg.get('adapter')}",
                              supported=sorted(REGISTRY))
        worker_agent(wcfg, name)
    keep_default = cfg.get("default_worker") if cfg.get("default_worker") in cfg["workers"] else None
    cfg["default_worker"] = args.default_worker or keep_default or (workers[0] if workers else None)
    if cfg["default_worker"] not in cfg["workers"]:
        raise BridgeError("bad_argument", f"默认执行方 {cfg['default_worker']} 不在执行方列表里",
                          workers=sorted(cfg["workers"]))
    cfg["default_worker_by_host"] = _host_defaults(cfg, _kv(getattr(args, "default_worker_by_host", None),
                                                            "--default-worker-by-host"), interactive)

    if interactive:
        mode = _ask("附件副本清理方式：manual=你要求时才清理，auto=自动清理", args.cleanup or "manual")
        keep = _ask("自动清理保留天数", str(args.keep_days if args.keep_days is not None else 30)) \
            if mode == "auto" else None
        default_timeout = args.timeout_minutes if args.timeout_minutes is not None else cfg["timeout_minutes"]
        try:
            cfg["timeout_minutes"] = float(_ask("默认超时（分钟）", str(default_timeout)))
        except ValueError:
            raise BridgeError("bad_argument", "超时必须是数字（分钟）") from None
        cfg["pandoc_bin"] = _ask("pandoc 路径（转换 docx 用，可空）", args.pandoc or found["pandoc_bin"]) or None
    else:
        mode = args.cleanup or cfg["cleanup"].get("mode") or "manual"
        if args.keep_days is not None:
            keep = args.keep_days
        elif cfg["cleanup"].get("keep_days") is not None:
            keep = cfg["cleanup"]["keep_days"]
        else:
            keep = 30 if mode == "auto" else None
        if args.timeout_minutes is not None:
            cfg["timeout_minutes"] = args.timeout_minutes
        cfg["pandoc_bin"] = args.pandoc or found["pandoc_bin"] or cfg.get("pandoc_bin")
    if mode not in ("manual", "auto"):
        raise BridgeError("bad_argument", "清理方式只能是 manual 或 auto")
    if mode == "auto":
        try:
            keep = int(keep)
        except (TypeError, ValueError):
            keep = 0
        if keep <= 0:
            raise BridgeError("bad_argument", "自动清理的保留天数必须是正整数")
    else:
        keep = None
    t = cfg.get("timeout_minutes")
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not (0 < t < float("inf")):
        raise BridgeError("bad_argument", "超时必须是正数（分钟）")
    cfg["cleanup"] = {"mode": mode, "keep_days": keep}
    if args.recent_hours is not None:
        cfg["recent_hours"] = args.recent_hours
    if cfg.get("pandoc_bin"):
        cfg["pandoc_bin"] = expand(cfg["pandoc_bin"])

    # 先确认数据目录可写，再发布配置：否则会留下一份指向不可写目录的配置
    path = config_path()
    data_dir = resolve_data_dir(None, dict(cfg, _path=path))
    probe_writable(data_dir)
    try:
        save_config(cfg, path)
    except StorageError as exc:
        raise BridgeError("config_unwritable", f"配置文件写不进去：{path}", **exc.details) from None
    warnings = [f"主窗口 {h} 不是已知的宿主（{'、'.join(KNOWN_HOSTS)}），skill 里没有它的用法说明"
                for h in cfg["main_agents"] if h not in KNOWN_HOSTS]
    return {"event": "configured", "config_path": path, "data_dir": data_dir,
            "main_agents": cfg["main_agents"], "default_worker": cfg["default_worker"],
            "default_worker_by_host": cfg["default_worker_by_host"], "warnings": warnings,
            "workers": {k: {kk: v[kk] for kk in ("bin", "model", "effort", "role_note")}
                        for k, v in cfg["workers"].items()},
            "cleanup": cfg["cleanup"], "timeout_minutes": cfg["timeout_minutes"],
            "pandoc_bin": cfg.get("pandoc_bin")}
