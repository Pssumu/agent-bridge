"""能力登记与判定（0.6.1 V1.1）：每个执行方在每个权限级别下能做什么，只在这里登记一处。

doctor、send、resume 都调用 assess()，用的是同一套判定：
- 静态登记（REGISTRY）：执行方 × 级别，按实测或机制写明每项能力的状态和首要原因、验收时的版本 / 平台 / 架构；
- 动态条件：平台、架构、版本探测结果、沙箱预检、本轮派发前的隔离复查（如 Codex 的 MCP 复查）。
不靠执行方自报。登记里没有的组合一律记为“未验证”。

状态只有四种：
- available   可用（这个级别允许、且有实测或机制依据）
- closed      关闭（桥接层主动关掉，有实测或机制依据）
- unsupported 不支持（这个组合给不了）
- unverified  未验证（关闭或开放的效果拿不出证据，或版本 / 平台 / 架构不是验收时的那个）

能力要求（--require、--network-rounds）是结构化派发参数，不从请求正文推断：要求的能力不是“可用”就拒绝，
不悄悄降级（check_requirements）。
"""

import platform as _platform
import sys

from .errors import BridgeError, NeedsUser

# 权限级别 → 对应的任务类型。本版只有只读审核一档（写入任务 0.6.1 移除；原生档、无沙箱档见 backlog L1、L3）。
LEVELS = {
    "review": {"task": "review", "label": "只读审核"},
}
TASK_LEVEL = {spec["task"]: name for name, spec in LEVELS.items()}

CAPS = {
    "read_project": "读项目内",
    "read_outside": "读项目外",
    "write": "写入",
    "exec": "执行命令",
    "exec_network": "命令联网",
    "web_tools": "网页工具",
    "mcp": "MCP",
    "native_skills": "原生 skill",
}
STATES = {"available": "可用", "closed": "关闭", "unsupported": "不支持", "unverified": "未验证"}

# 不算“能力”、单独说明的几项（doctor 和回执里原样给出）
COMMON_NOTES = {
    "skill_attachments": "随请求附带的 SKILL.md 当作参考附件读取；skill 里的脚本、hooks、MCP 不会生效",
    "model_api": "执行方连接它自己的模型服务，这不算“联网”",
}

_DSH_PATCH = "--patch 按已登记的插件清单关闭"

# 执行方 adapter → 级别 → {"verified_on": 验收版本, "platforms" / "arches": 验收平台和架构,
#                         "caps": {能力: (状态, 首要原因)}, "outbound": 客户端自身的后台出站说明}
REGISTRY = {
    "codex": {
        "review": {
            "verified_on": "0.172.0", "platforms": ("darwin",), "arches": ("arm64",),
            "caps": {
                "read_project": ("available", "只读沙箱允许读取（0.172.0 实测）"),
                "read_outside": ("available", "只读沙箱不限制读取范围（0.172.0 实测）"),
                "write": ("closed", "只读沙箱拒绝写入，shell 和 apply_patch 都被拒（0.172.0 实测）"),
                "exec": ("unverified", "命令工具仍在，只能在只读沙箱里运行；只读命令作为能力的验收在 0.6.2（V2.3），"
                                       "本版不能要求"),
                "exec_network": ("closed", "沙箱拒绝命令联网，外网和本机端口都被拒（0.172.0 实测）"),
                "web_tools": ("unverified", "每轮显式传 web_search=\"disabled\"，但关闭效果本地读不出（0.6.2 V2.2 再验证）"),
                "mcp": ("closed", "每轮按名字关闭全部 MCP，派发前用同一组参数复查（0.172.0 实测）"),
                "native_skills": ("closed", "不列出 skill 清单、关闭内置 skill（0.172.0 实测）；执行方仍能读 SKILL.md 文件"),
            },
            "outbound": "认证和模型请求照常；OpenTelemetry 导出和使用统计已关闭",
        },
    },
    "claude": {
        "review": {
            "verified_on": "2.1.316", "platforms": ("darwin",), "arches": ("arm64",),
            "caps": {
                "read_project": ("available", "--tools 只给 Read / Grep / Glob（2.1.316 实测）"),
                "read_outside": ("available", "读取工具不限路径，项目外的附件副本也能读（2.1.316 实测）"),
                "write": ("closed", "--tools 不含写入工具，dontAsk 拒绝其余调用（2.1.316 实测）"),
                "exec": ("closed", "--tools 不含 Bash（2.1.316 实测）"),
                "exec_network": ("closed", "没有命令工具"),
                "web_tools": ("closed", "--tools 不含 WebSearch / WebFetch"),
                "mcp": ("closed", "--strict-mcp-config，并禁用 mcp__*（2.1.316 实测项目 MCP 不触发）"),
                "native_skills": ("closed", "--safe-mode 关闭 skills、插件、hooks（2.1.316 实测）"),
            },
            "outbound": "认证、模型请求和客户端自身的遥测不受桥接层控制；有托管配置时拒绝启用",
        },
    },
    "dsh": {
        "review": {
            "verified_on": "0.2.2-rc.5", "platforms": ("darwin",), "arches": ("arm64",),
            "caps": {
                "read_project": ("available", "read-only 沙箱允许读取（0.2.2-rc.5 实测）"),
                "read_outside": ("available", "read-only 沙箱不限制读取范围（0.2.2-rc.5 实测）"),
                "write": ("closed", "read-only Seatbelt 沙箱禁止写文件（0.2.2-rc.5 实测）"),
                "exec": ("closed", f"{_DSH_PATCH} bash / pwsh / 后台任务"),
                "exec_network": ("closed", "没有命令工具（dsh 沙箱本身不限制联网）"),
                "web_tools": ("closed", f"{_DSH_PATCH}联网搜索和抓取插件"),
                "mcp": ("closed", f"{_DSH_PATCH} mcp-resources"),
                "native_skills": ("closed", f"{_DSH_PATCH} skill 插件"),
            },
            "outbound": "认证走 API key，模型请求照常；其余客户端出站没有核查",
        },
    },
}


def level_of(meta):
    """run 的级别：0.6.1 起记在 meta["level"]；只有确实没有 level 的旧记录才按任务类型推出。
    记录里的级别不认识、或和任务类型对不上 → data_corrupt。历史写入 run（task=implement）没有对应级别，
    调用方要先用 core.resume_blocker 拦下，不会走到这里。"""
    task = meta.get("task", "review")
    if "level" not in meta:
        if not isinstance(task, str) or task not in TASK_LEVEL:
            raise BridgeError("data_corrupt", f"run 记录的任务类型不认识：{task}", run_id=meta.get("run_id"))
        return TASK_LEVEL[task]
    level = meta["level"]
    if not isinstance(level, str) or not isinstance(task, str) or level not in LEVELS or LEVELS[level]["task"] != task:
        raise BridgeError("data_corrupt", f"run 记录的级别（{level}）和任务类型（{task}）对不上，不能续接；"
                          "不要自己改记录，告诉用户", run_id=meta.get("run_id"), level=level, task=task)
    return level


def evidence_current(adapter_name, version, platform=None, machine=None):
    """安装自检用：这个版本、平台和架构是不是登记证据时的那个（运行时的沙箱预检不在这里，以 doctor 为准）。"""
    entry = REGISTRY.get(adapter_name, {}).get("review")
    return bool(entry) and version == entry["verified_on"] and (platform or sys.platform) in entry["platforms"] \
        and (machine or _platform.machine()) in entry["arches"]


def _all(state, reason):
    return {cap: {"state": state, "reason": reason} for cap in CAPS}


def _evidence_gap(adapter, entry, *, version, preflight, platform, machine, static):
    """登记的证据在当前环境下还成立吗？不成立返回原因（成立返回 None）。"""
    if platform not in entry["platforms"]:
        return f"只在 {'、'.join(entry['platforms'])} 上验收过，当前平台 {platform}"
    if machine not in entry["arches"]:
        return f"只在 {'、'.join(entry['arches'])} 上验收过，当前架构 {machine}"
    if static:
        return None
    if version is None:
        return "还没探测执行方版本"
    # 证据按验收时的确切版本登记：版本门槛放行的同一发行线新版本（如 0.172.1）也拿不出这份证据
    got = getattr(version.get("probe"), "version", None)
    if version.get("status") == "blocked" or got != entry["verified_on"]:
        return f"版本 {got or '未知'} 不是验收版本 {entry['verified_on']}"
    if preflight and adapter.spec.tasks["review"].isolation == "sandbox":
        return f"派发前的沙箱预检没能确认（{preflight.get('code')}）"
    return None


def assess(adapter, level, *, version=None, review=None, platform=None, machine=None, preflight=None, static=False):
    """判定一个执行方在一个级别下的能力。

    - version：adapter.version_check() 的结果（None = 还没探测：证据记为未验证）；
    - review：本轮 prepare_review 的结果（ReviewPrep），只有派发时才有；
    - platform / machine：默认 sys.platform / platform.machine()；
    - preflight：adapter.preflight() 的结果（不阻塞的问题，如 Codex 的 sandbox_unverified，会让依赖沙箱的项失去证据）；
    - static=True：只看静态登记（不探测版本，needs_user 回执里给主窗口看的说明），结果带 evidence 注明。
    返回 {"level", "label", "supported", "reason", "caps": {能力: {"state", "reason"}}, "notes", "line", ...}。"""
    spec = LEVELS[level]
    out = {"level": level, "label": spec["label"], "supported": True, "reason": None, "notes": dict(COMMON_NOTES)}
    entry = REGISTRY.get(adapter.name, {}).get(level)
    if spec["task"] not in adapter.tasks:
        out.update(supported=False, reason=f"执行方不支持{spec['label']}")
        out["caps"] = _all("unsupported", out["reason"])
    elif entry is None:
        out["caps"] = _all("unverified", "这个组合的能力没有登记")
    else:
        out["caps"] = {cap: {"state": st, "reason": why} for cap, (st, why) in entry["caps"].items()}
        for cap in CAPS:   # 登记漏了某项：按未验证处理，不当作关闭
            out["caps"].setdefault(cap, {"state": "unverified", "reason": "这一项没有登记"})
        out["verified_on"] = entry["verified_on"]
        out["notes"]["client_outbound"] = entry["outbound"]
        gap = _evidence_gap(adapter, entry, version=version, preflight=preflight, static=static,
                            platform=platform or sys.platform, machine=machine or _platform.machine())
        if static:
            out["evidence"] = "只按静态登记（没有探测版本，派发时按实际版本复核）"
        if gap:
            # 证据来自验收时的版本、平台和沙箱：对不上就拿不出证据，记为未验证（不是“关闭”）
            out["evidence"] = gap
            out["notes"]["client_outbound"] = f"{gap}，本轮未验证；验收时的情况：{entry['outbound']}"
            for item in out["caps"].values():
                if item["state"] in ("available", "closed"):
                    item.update(state="unverified", reason=f"{gap}；登记依据：{item['reason']}")
        elif review is not None and "mcp_servers" in ((review.isolation or {}).get("verified") or []):
            out["caps"]["mcp"]["reason"] = "本轮派发前已复查：全部 MCP 已关闭"
    out["line"] = summary_line(adapter, out)
    return out


def summary_line(adapter, result):
    """主窗口确认时展示的一行，例如“codex · 只读审核 · 可用：读项目内、读项目外 · 未验证：执行命令、网页工具 ·
    关闭：写入、命令联网、MCP、原生 skill”。"""
    head = [adapter.agent, result["label"]]
    if not result["supported"]:
        return " · ".join(head + [f"不支持：{result['reason']}"])
    parts = []
    for state in ("available", "unverified", "closed", "unsupported"):
        names = [CAPS[c] for c, item in result["caps"].items() if item["state"] == state]
        if names:
            parts.append(f"{STATES[state]}：{'、'.join(names)}")
    return " · ".join(head + parts)


def brief(result):
    """回执里用的精简形式：每项只给状态；完整原因记在本轮记录里。"""
    return {"level": result["level"], "line": result["line"],
            "states": {cap: item["state"] for cap, item in result["caps"].items()}}


def normalize_requirements(require=None, network_rounds=None):
    """结构化派发参数 → 要求的能力列表（去重、保持顺序）。"""
    caps = []
    for cap in require or []:
        if cap not in CAPS:
            raise BridgeError("bad_argument", f"不认识的能力：{cap}", supported=list(CAPS))
        if cap not in caps:
            caps.append(cap)
    if network_rounds is not None and (isinstance(network_rounds, bool) or not isinstance(network_rounds, int)
                                       or network_rounds < 1):
        raise BridgeError("bad_argument", "--network-rounds 必须是正整数", network_rounds=network_rounds)
    return caps


def check_requirements(result, require, network_rounds=None, *, stage, persisted=()):
    """要求的能力不是“可用”就拒绝（needs_user，退出码 3），写明是哪项、什么原因；不悄悄降级。
    按轮联网（--network-rounds）本版还没有开放：不论执行方如何一律不支持（0.6.3 V3.1 开放）。
    persisted 是这个 run 已登记的要求（续接去不掉），回执里单独列出。"""
    problems = []
    if network_rounds is not None:
        problems.append({"capability": "web_tools", "requirement": f"network_rounds={network_rounds}",
                         "state": "unsupported", "reason": "按轮联网还没有开放（计划在 0.6.3）"})
    for cap in require:
        item = result["caps"][cap]
        if item["state"] != "available":
            problems.append({"capability": cap, "state": item["state"], "reason": item["reason"]})
    if not problems:
        return
    text = "；".join(f"{CAPS[p['capability']]}{STATES[p['state']]}（{p['reason']}）" for p in problems)
    hint = "请告诉用户，由用户换执行方、或去掉这项要求"
    kept = [p["capability"] for p in problems if p["capability"] in persisted]
    if kept:
        hint += ("；其中 " + "、".join(CAPS[c] for c in kept) + " 是这个 run 已登记的要求，续接去不掉，"
                 f"要去掉只能问过用户后新开 run（send --new --level {result['level']} …，不带这项要求）")
    raise NeedsUser("capability_unavailable", f"要求的能力不可用：{text}。{hint}",
                    stage=stage, level=result["level"], problems=problems, capabilities=result["line"],
                    persisted=kept)
