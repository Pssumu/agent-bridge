"""send / resume / clean 的核心流程。

不变量：
- send 是“新话题”入口：会话已绑定、或同项目同执行方最近有别的对话的 run → needs_user，不派发。
- 一轮只有在 退出码 0 + turn.completed + 回复通过 schema 校验 时才算完成。
- 失败只记录证据，不自动重试。
"""

import contextlib
import copy
import json
import os
import secrets
import shutil

from . import capabilities, convert, mailbox, paths
from .adapters import REMOVED_ADAPTERS
from .adapters import get_adapter
from .adapters.base import RoundRequest
from .adapters.runner import CLEAN_STATES, group_state
from .config import skill_file, worker_config
from .identity import check_not_self, worker_agent
from .errors import (EXIT_FAILED, EXIT_INTERRUPTED, EXIT_OK, BridgeError, LockBusy, NeedsUser, StorageError,
                     storage_error)
from .fsutil import (atomic_write_json, atomic_write_text, file_lock, makedirs, now, now_iso, parse_iso,
                     probe_writable)
from .hosts import binding_hosts, default_host_warning, resolve_host, run_owner
from .receipt import emit, render_reply_md
from .sessions import SessionStore, binding_key, bindings_for, host_key
from .validate import validate

# 任务类型：schema 和开场白模板。新增任务类型在这里登记，并在 adapter.tasks 里声明支持。
TASKS = {
    "review": {"schema": "schemas/review.schema.json",
               "first": "review-preamble.md", "next": "review-followup.md"},
}
# 历史记录里可能出现的任务类型（读绑定、find 用）：implement 是 0.4.0–0.6.0 的写入任务，0.6.1 移除，只能查看
HISTORIC_TASKS = ("review", "implement")
REPLY_MAX_BYTES = 2 << 20    # 回复文件读取上限


def _task_spec(task):
    spec = TASKS.get(task)
    if not spec:
        raise BridgeError("unknown_task", f"不支持的任务类型：{task}", supported=sorted(TASKS))
    return spec


def _test_review_template():
    """测试用（只读隔离验收探针）：AGENT_BRIDGE_TESTING=1 且 AGENT_BRIDGE_TEST_REVIEW_TEMPLATE 指向一个文件时，
    只读审核的开场白换成这个文件。只换给模型看的文字，执行方的启动参数、隔离预检、沙箱都不变——
    探针要验证的正是“模型真去尝试时由系统拦住”，而正式开场白里的“只读”会让模型不去尝试。"""
    path = os.environ.get("AGENT_BRIDGE_TEST_REVIEW_TEMPLATE")
    if os.environ.get("AGENT_BRIDGE_TESTING") != "1" or not path or not os.path.isfile(path):
        return None
    # 只认系统临时目录里的文件（探针用 mkdtemp 建）：正式环境误继承了这两个变量、指向别处的文件时也不生效
    import tempfile
    real, tmp = os.path.realpath(path), os.path.realpath(tempfile.gettempdir())
    return real if os.path.commonpath([real, tmp]) == tmp else None


def _render(template_name, values, path=None):
    with open(path or skill_file("templates", template_name), encoding="utf-8") as fh:
        text = fh.read()
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def _title_from(body, fallback):
    for line in body.splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not line.startswith("---"):
            return line[:60]
    return fallback


def _read_request(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            body = fh.read()
    except OSError as exc:
        raise BridgeError("request_unreadable", f"读不到请求文件：{path}（{exc.strerror}）") from None
    if not body.strip():
        raise BridgeError("request_empty", "请求文件是空的")
    return body


def _project_dir(path):
    real = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(real):
        raise BridgeError("project_missing", f"项目目录不存在：{real}")
    return real


def _role_note(wcfg):
    note = (wcfg.get("role_note") or "").strip()
    return f"- 用户给你设定的分工：{note}\n" if note else ""


def _effective(value, fallback):
    return value if value not in (None, "") else fallback


def _timeout_minutes(cfg, args):
    value = args.timeout_minutes if args.timeout_minutes is not None else cfg.get("timeout_minutes")
    if value is None:
        value = 20
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 < value < float("inf")):
        raise BridgeError("bad_argument", "超时必须是有限的正数（分钟）", timeout_minutes=value)
    return value


# ---------------------------------------------------------------- send / resume

def _check_adapter(adapter):
    problems = adapter.check()
    if problems:
        raise BridgeError("worker_unavailable", "执行方不可用，请检查配置或重新 setup", problems=problems)
    warnings = []
    version = adapter.version_check()   # 只探测一次：结果留在 adapter 上，启动参数和能力判定都用它
    adapter.version_result = version
    if version["status"] == "blocked":
        p = version["probe"]
        raise BridgeError(version["code"], version["message"], adapter=adapter.name, version=p.version,
                          reason=p.reason)
    if version["status"] == "allowed":
        warnings.append(f"[{version['code']}] {version['message']}")
    problem = adapter.preflight()
    adapter.preflight_result = problem if problem and not problem.get("blocking") else None
    if problem and problem.get("blocking"):
        # 例如主窗口的命令跑在 Seatbelt 沙箱里，执行方自己的只读沙箱套不上去：不派发，不浪费额度
        problem = dict(problem)
        problem.pop("blocking")
        raise BridgeError(problem.pop("code"), problem.pop("message"), **problem)
    return warnings + ([f"[{problem['code']}] {problem['message']}"] if problem else [])


def _level_lines(adapter):
    """每个级别的一行能力说明（静态登记，不探测版本）：needs_user 回执里给主窗口转告用户。"""
    return {lv: capabilities.assess(adapter, lv, static=True)["line"] for lv in capabilities.LEVELS}


def _send_level(args, adapter, worker):
    """send 必须显式指定权限级别（--level）：没指定就 needs_user（退出码 3），不默认、不自动放宽。
    --task 是旧参数，给了就必须和级别对应。返回 (级别, 任务类型)。"""
    level = getattr(args, "level", None)
    if not level:
        raise NeedsUser("level_required", "没有指定权限级别：请加 --level review（只读审核，本版唯一的级别）",
                        worker=worker, levels=_level_lines(adapter))
    task = capabilities.LEVELS[level]["task"]
    if getattr(args, "task", None) and args.task != task:
        raise BridgeError("bad_argument", f"--task {args.task} 和 --level {level} 不一致；只写 --level 就够了",
                          level=level, task=args.task)
    return level, task


def _resume_requirements(meta, args):
    """续接的能力要求 = 这个 run 已登记的（去不掉）+ 这次新加的。返回 (已登记的, 合并后的)。"""
    persisted = list((meta.get("requirements") or {}).get("require") or [])
    merged = capabilities.normalize_requirements(persisted + list(getattr(args, "require", None) or []),
                                                 getattr(args, "network_rounds", None))
    return persisted, merged


def resume_blocker(meta, cfg=None):
    """这个 run 现在为什么不能续接：返回 (原因码, 说明)；能续接返回 None。send / resume / find 共用。
    - data_corrupt：任务类型、执行方字段的类型不对，或执行方名缺失 / 为空（记录损坏）；
    - task_removed：0.4.0–0.6.0 的写入任务（implement），0.6.1 移除；task_unknown：别的不认识的任务类型；
    - adapter_removed：执行方的 adapter 已移除（如 0.6.1 的 opencode）；
    - 给了 cfg 时再核对当前配置（不启动执行方）：worker_missing（执行方已不在配置里）、
      worker_changed（同名执行方现在是另一种实现）。"""
    task, adapter, worker = meta.get("task", "review"), meta.get("adapter"), meta.get("worker")
    # worker 必须是非空名字：缺失 / null / 空字符串时 worker_config 会退回默认执行方，把历史会话交给别人
    if not isinstance(task, str) or not isinstance(worker, str) or not worker.strip() or \
            not all(isinstance(x, (str, type(None))) for x in (adapter, meta.get("agent"))):
        return "data_corrupt", "这个 run 记录里的任务类型或执行方字段不对（记录损坏），只能用 show 查看；不要自己改记录，告诉用户"
    if task == "implement":
        return "task_removed", "这是写入任务的记录：写入任务在 0.6.1 移除，只能用 show / list 查看"
    if task not in TASKS:
        return "task_unknown", f"这个 run 的任务类型 {task} 不认识，只能用 show / list 查看"
    if adapter in REMOVED_ADAPTERS:
        return "adapter_removed", (f"这个 run 的执行方（adapter {adapter}）在 {REMOVED_ADAPTERS[adapter]} 移除，"
                                   "只能用 show / list 查看")
    if cfg is not None:
        wcfg = (cfg.get("workers") or {}).get(worker)
        if not isinstance(wcfg, dict):
            return "worker_missing", f"这个 run 的执行方 {worker} 已经不在配置里，续接不了"
        try:
            agent = worker_agent(wcfg, worker)
        except BridgeError:
            agent = None
        if wcfg.get("adapter") != adapter or (meta.get("agent") and meta.get("agent") != agent):
            return "worker_changed", f"执行方 {worker} 现在配置成了另一种实现，原来的会话续接不了"
    return None


def _refuse_historic(meta):
    """resume 用：记录本身就续接不了（损坏、已移除的任务或执行方）→ 在查执行方配置、加锁、探测之前拒绝。
    执行方不在配置里、实现变了，交给 worker_config / _check_same_worker 报（unknown_worker / worker_changed）。"""
    blocker = resume_blocker(meta)
    if not blocker:
        return
    if blocker[0] == "data_corrupt":
        raise BridgeError("data_corrupt", blocker[1], run_id=meta.get("run_id"))
    raise BridgeError("unsupported_task", blocker[1], run_id=meta.get("run_id"), reason=blocker[0],
                      task=meta.get("task", "review"), adapter=meta.get("adapter"))


def send(cfg, data_dir, args):
    host, host_source = resolve_host(args.host)
    worker, wcfg = worker_config(cfg, args.worker, host)
    check_not_self(host, worker, wcfg)
    adapter = get_adapter(wcfg)
    level, task = _send_level(args, adapter, worker)
    require = capabilities.normalize_requirements(getattr(args, "require", None), getattr(args, "network_rounds", None))
    _task_spec(task)
    if task not in adapter.tasks:
        raise BridgeError("unsupported_task", f"执行方 {worker} 不支持 {task} 任务", supported=list(adapter.tasks))
    probe_writable(data_dir)   # 先确认数据目录可写：失败时什么状态都不留下
    preflight_warnings = _check_adapter(adapter)
    caps = capabilities.assess(adapter, level, version=adapter.version_result, preflight=adapter.preflight_result)
    capabilities.check_requirements(caps, require, getattr(args, "network_rounds", None), stage="precheck")
    project = _project_dir(args.project)
    _timeout_minutes(cfg, args)
    body = _read_request(args.request_file)
    attachments = convert.check_readable(args.attach or [], cfg.get("pandoc_bin"))
    key = host_key(host, args.host_session)
    bkey = binding_key(key, worker, task)
    warnings = [w for w in (default_host_warning(host_source),) if w] + preflight_warnings

    if (cfg.get("cleanup") or {}).get("mode") == "auto":
        keep = (cfg.get("cleanup") or {}).get("keep_days")
        if not isinstance(keep, int) or isinstance(keep, bool) or keep <= 0:
            raise BridgeError("bad_config", "自动清理的保留天数必须是正整数，请重新 setup", keep_days=keep)
        try:
            clean(data_dir, older_than_days=keep, quiet=True)
        except BridgeError:
            pass

    store = SessionStore(data_dir)
    title = args.title or _title_from(body, "review")

    def conflicts(sessions, own_run=None):
        """send 的冲突检查。先在只读快照上做一次（尽早拒绝），派发登记时在会话锁里再做一次。"""
        unverified = []
        bound = _bound_run(data_dir, sessions, key, worker, task, unverified, cfg=cfg)
        if args.new:
            return
        if bound and bound != own_run:
            raise NeedsUser("binding_exists",
                            "当前对话已经有一个话题；续接请用 resume，确认要新开请问过用户后加 --new",
                            run_id=bound)
        if unverified:
            raise NeedsUser("binding_unverified",
                            "当前对话有一条旧版本留下的绑定，无法确认它属于这个对话（run 被别的对话续接过，或记录读不了）；"
                            "请把这些 run 告诉用户，由用户决定续接（resume）还是新开（--new）",
                            runs=unverified)
        hours = cfg.get("recent_hours") or 0
        if hours > 0:
            recent = _recent_runs(data_dir, project, worker, task, hours, cfg, exclude_key=key, host=host,
                                  bound=binding_hosts(sessions["bindings"]), exclude_run=own_run)
            if recent:
                raise NeedsUser(
                    "recent_runs",
                    f"这个项目最近 {hours} 小时内有同一主窗口（{host}）别的对话的 {worker} 话题；请问用户接哪一个（resume）或新开（--new）",
                    runs=recent,
                )

    conflicts(store.snapshot())
    meta = {
        "title": title,
        "level": level,
        "task": task,
        "host": host,
        "host_session": key,
        "worker": worker,
        "adapter": wcfg.get("adapter"),
        "agent": adapter.agent,   # 新 run 记下实际启动的 agent 程序；续接时核对
        "project_dir": project,
        "native_session_id": None,
        "model": _effective(args.model, wcfg.get("model")),
        "effort": _effective(args.effort, wcfg.get("effort")),
        "status": "preparing",   # 派发登记之前：不算近期候选，clean 也不碰
        "attachments": [],
        "rounds": [],
    }
    if require:
        meta["requirements"] = {"require": require}   # 结构化能力要求：之后每轮续接都在 accepted 前复核
    run_id, run_dir, meta = mailbox.create_run(data_dir, title, meta)
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(file_lock(mailbox.run_lock(run_dir), blocking=False))
    except BaseException:
        _mark_not_dispatched(run_dir, meta)
        raise

    def final_check(sessions):
        conflicts(sessions, own_run=run_id)

    def commit(progress):
        return _commit_dispatch(data_dir, run_dir, meta, bkey, worker, task, progress, check=final_check)

    progress = {"accepted": False}
    with stack:
        try:
            return _execute(cfg, data_dir, run_dir, meta, wcfg, adapter, body, attachments, args,
                            meta.get("model"), meta.get("effort"), warnings, progress, commit=commit)
        except BaseException:
            if not progress["accepted"]:
                _mark_not_dispatched(run_dir, meta)   # 绑定没发布（或已撤销），只需把 run 记成未派发
            raise


def _mark_not_dispatched(run_dir, meta):
    """派发前失败的新 run：保留记录供排查，但 recent_runs、绑定查找都不再把它当候选。"""
    meta["status"] = "failed"
    meta["error"] = {"code": "not_dispatched", "message": "派发前失败，执行方没有收到任务"}
    try:
        mailbox.save_meta(run_dir, meta)
        return True
    except BridgeError:
        return False


def _not_dispatched(meta):
    return (meta.get("error") or {}).get("code") == "not_dispatched"


def _commit_dispatch(data_dir, run_dir, meta, bkey, worker, task, progress, check=None, drop_key=None,
                     meta_first=False):
    """派发登记：在同一段会话锁里完成 最终复核 → 写绑定（sessions.json）→ 把 meta 存成 running。
    别的进程在锁里要么看到全部、要么什么都看不到，也就不会把一条还没提交的绑定当成自己的“原值”。

    两步写盘的顺序按“哪一步留下半截更无害”来定：
    - send（新 run）：先绑定、后 meta。meta 写不进去（如磁盘满）时绑定尽力撤回；撤不回的话，绑定指向的
      run 仍是 preparing——_bound_run 和 recent_runs 都不把 preparing 当有效话题，不会挡住下一次派发。
    - resume（meta_first）：先 meta、后绑定。续接的是已有 run，状态本来就是 completed 之类，
      “preparing 不算”的保护用不上；所以绑定必须等 meta 写成功后才动。绑定写不进去时当前对话仍指向原 run，
      由调用方尽力把 meta 恢复成原记录（恢复不了，这一轮停在 running，下次续接会标成 interrupted）。
    返回 undo：登记之后、真正启动执行方之前失败（例如输出 accepted 时管道断了）时撤销绑定。"""
    dropped, prev = None, None
    store = SessionStore(data_dir)
    with file_lock(store.lock_path):
        sessions = store._load()
        if check:
            check(sessions)
        before = copy.deepcopy(sessions)
        if bkey:
            prev = sessions["bindings"].get(bkey)
            if prev and "worker" not in prev and prev.get("run_id") != meta["run_id"]:
                # 没有结构化字段、指向别的 run 的旧记录（能走到这里说明已确认不属于当前对话，或用户加了 --new）：
                # 挪到 displaced 里保存，不悄悄丢掉
                sessions.setdefault("displaced", {})[f"{bkey}@{prev.get('run_id')}"] = prev
            SessionStore.bind(sessions, bkey, meta["run_id"], worker, task)
            old = sessions["bindings"].get(drop_key) if drop_key else None
            if old and old.get("run_id") == meta["run_id"] and "worker" not in old:
                dropped = sessions["bindings"].pop(drop_key)
        if meta_first:
            mailbox.save_meta(run_dir, meta)
            progress["meta_saved"] = True
            if bkey:
                atomic_write_json(store.path, sessions)   # 失败 → 绑定没动，调用方恢复 meta
        else:
            if bkey:
                atomic_write_json(store.path, sessions)   # 失败 → 什么都没提交
            try:
                mailbox.save_meta(run_dir, meta)
            except BaseException:
                if bkey:
                    with contextlib.suppress(BridgeError):
                        atomic_write_json(store.path, before)   # 尽力撤回绑定（撤不回也无害，见上）
                raise
            progress["meta_saved"] = True
    # 走到这里：sessions.json 已提交

    def undo():
        if not bkey:
            return None
        try:
            with SessionStore(data_dir).locked() as sessions:
                if (sessions["bindings"].get(bkey) or {}).get("run_id") == meta["run_id"]:
                    if prev:
                        sessions["bindings"][bkey] = prev
                    else:
                        del sessions["bindings"][bkey]
                if dropped and drop_key not in sessions["bindings"]:
                    sessions["bindings"][drop_key] = dropped
            return None
        except BridgeError as exc:
            return {"binding": bkey, "code": exc.code}
    return undo


def resume(cfg, data_dir, args):
    run_dir = mailbox.run_path(data_dir, args.run)
    meta = mailbox.load_meta(run_dir)
    host, host_source = resolve_host(args.host)
    # 先用只读快照判定归属，再碰执行方：跨主窗口续接时应该先看到 host_mismatch，
    # 而不是被执行方不可用、版本探测之类的错误盖住（持锁后还会复核一次）。
    _check_owner(meta, SessionStore(data_dir).snapshot(), host)
    _refuse_historic(meta)   # 写入任务、已移除的执行方、损坏的记录：在查执行方配置、加锁、探测之前就拒绝
    worker, wcfg = worker_config(cfg, meta["worker"])
    _check_same_worker(meta, wcfg, worker)
    check_not_self(host, worker, wcfg)
    adapter = get_adapter(wcfg)
    level = capabilities.level_of(meta)
    # 本版只有一个级别，CLI 也只接受 review，这里暂时走不到；以后加级别时它保证续接不能改级别
    if getattr(args, "level", None) and args.level != level:
        raise NeedsUser("level_mismatch", f"这个 run 的级别是 {level}，续接不能改级别", run_id=meta["run_id"],
                        level=level, requested=args.level)
    persisted, require = _resume_requirements(meta, args)
    if not os.path.isdir(meta["project_dir"]):
        raise BridgeError("project_missing", f"这个 run 的项目目录不存在了：{meta['project_dir']}")
    if args.project and _project_dir(args.project) != meta["project_dir"]:
        raise NeedsUser("project_mismatch", "指定的项目目录和这个 run 不一致；请和用户确认",
                        run_project=meta["project_dir"])
    if not meta.get("native_session_id"):
        raise NeedsUser("no_native_session",
                        "这个 run 没有拿到执行方会话 ID（可能在启动阶段失败），无法续接；请问用户是否新开",
                        run_id=meta["run_id"])
    _timeout_minutes(cfg, args)
    body = _read_request(args.request_file)
    attachments = convert.check_readable(args.attach or [], cfg.get("pandoc_bin"))
    key = host_key(host, args.host_session)
    probe_writable(data_dir)
    warnings = [w for w in (default_host_warning(host_source),) if w] + _check_adapter(adapter)
    # 已登记的能力要求每轮都复核：现在不可用（版本变了、配置变了）就拒绝，不悄悄降级
    capabilities.check_requirements(
        capabilities.assess(adapter, level, version=adapter.version_result, preflight=adapter.preflight_result),
        require, getattr(args, "network_rounds", None), stage="precheck", persisted=persisted)

    with file_lock(mailbox.run_lock(run_dir), blocking=False):
        meta = mailbox.load_meta(run_dir)
        # 持锁后复核归属：不属于当前主窗口就什么都不写（连本轮目录都不建）
        _check_owner(meta, SessionStore(data_dir).read(), host)
        # 上一次运行的执行方可能还没停（清理记录没解除）：自动复核，复核不了就拒绝
        _check_markers(run_dir, meta)
        _check_same_worker(meta, wcfg, worker)   # 持锁重读后复核：加锁前看到的 meta 可能已过时
        _refuse_historic(meta)
        if capabilities.level_of(meta) != level:
            raise BridgeError("data_corrupt", "续接期间这个 run 的级别或任务类型变了，不能续接；告诉用户",
                              run_id=meta.get("run_id"))
        # 能力要求以持锁重读的记录为准再合并（别的续接可能刚登记过新要求），accepted 前在 _execute 里复核
        persisted, require = _resume_requirements(meta, args)
        original = copy.deepcopy(meta)   # 归属证据和派发前失败时的恢复点，都以磁盘上的原记录为准
        # 下面只改内存里的 meta；派发登记（_commit_dispatch）时才写盘
        if not meta.get("host"):
            meta["host"] = host   # 旧记录缺 host：归属已经确认，补上
        if key:
            meta["host_session"] = key
        if require:
            meta["requirements"] = dict(meta.get("requirements") or {}, require=require)
        if meta.get("status") in mailbox.ACTIVE_STATES:
            # 上一轮在运行中崩溃（锁已释放）：标记中断，不重发上一轮。
            for rnd in meta["rounds"]:
                if rnd.get("status") in mailbox.ACTIVE_STATES:
                    rnd.update(status="interrupted", ended=now_iso())
        meta["status"] = "accepted"
        task = meta.get("task", "review")

        def final_check(sessions):
            _check_owner(original, sessions, host)

        def commit(progress):
            # 最终复核用原记录（没被补写 host 的那份）+ 最新的会话数据；没有会话 ID 也照样复核
            return _commit_dispatch(data_dir, run_dir, meta, binding_key(key, meta["worker"], task) if key else None,
                                    meta["worker"], task, progress, check=final_check, drop_key=key,
                                    meta_first=True)

        # 默认沿用首轮（meta 顶层）的模型；单次覆盖只作用于这一轮，不改默认。
        model = _effective(args.model, meta.get("model"))
        effort = _effective(args.effort, meta.get("effort"))
        progress = {"accepted": False, "persisted_requirements": persisted}
        try:
            return _execute(cfg, data_dir, run_dir, meta, wcfg, adapter, body, attachments, args, model, effort,
                            warnings, progress, commit=commit)
        except BaseException:
            if not progress["accepted"] and progress.get("meta_saved"):
                with contextlib.suppress(BridgeError):   # 登记过但没派发：把记录恢复成原样
                    mailbox.save_meta(run_dir, original)
            raise


def _execute(cfg, data_dir, run_dir, meta, wcfg, adapter, body, attachment_paths, args, model, effort,
             warnings=(), progress=None, commit=None):
    """准备本轮并派发。

    - accepted 之前：准备本轮文件（只改内存）→ commit()（同一段会话锁里：复核、写绑定、meta 存成 running）
      → 输出 accepted。任何一步失败都原样抛出：内存里去掉这一轮，已提交的绑定撤销；
      磁盘上的 meta 由调用方处理（send 记成 not_dispatched，resume 恢复原记录）。
    - accepted 之后：任何存储错误都收敛成一条 final（退出码 1），不能让主窗口误以为没派发。"""
    progress = progress if progress is not None else {}
    saved_attachments = list(meta["attachments"])
    saved_rounds = len(meta["rounds"])
    undo = None
    try:
        rnd, rdir, n, task, schema_path, prompt, new_entries = _prepare_round(
            cfg, run_dir, meta, wcfg, adapter, body, attachment_paths, args, model, effort)
        review = adapter.prepare_review(meta["project_dir"])
        if review.isolation:
            rnd["isolation"] = review.isolation
        # 本轮实际生效的能力（同 doctor 的判定，加上本轮的隔离复查）；要求的能力在 accepted 之前最后复核一次
        caps = capabilities.assess(adapter, capabilities.level_of(meta), version=getattr(adapter, "version_result", None),
                                   preflight=getattr(adapter, "preflight_result", None), review=review)
        capabilities.check_requirements(caps, (meta.get("requirements") or {}).get("require") or [],
                                        getattr(args, "network_rounds", None), stage="dispatch",
                                        persisted=progress.get("persisted_requirements", ()))
        rnd["capabilities"] = {"level": caps["level"], "line": caps["line"], "caps": caps["caps"],
                               "verified_on": caps.get("verified_on"), "notes": caps["notes"]}
        rnd["status"] = "running"
        meta["status"] = "running"
        timeout_min = _timeout_minutes(cfg, args)
        if commit:
            undo = commit(progress)
        else:
            mailbox.save_meta(run_dir, meta)
        emit({
            "event": "accepted", "run_id": meta["run_id"], "round": n, "worker": meta["worker"], "task": task,
            "level": caps["level"], "capabilities": capabilities.brief(caps),
            "model": model, "effort": effort, "run_dir": run_dir,
            "timeout_minutes": timeout_min,
            "warnings": (list(warnings) + list(review.warnings) +
                         [w for e in new_entries for w in e.get("warnings", [])])[:8],
            **({"isolation": rnd["isolation"]} if rnd.get("isolation") else {}),
            **({"test_template": True} if rnd.get("test_template") else {}),
        })
    except BaseException as exc:
        del meta["rounds"][saved_rounds:]
        meta["attachments"] = saved_attachments
        left = undo() if undo else None
        if left and isinstance(exc, BridgeError):
            exc.details["cleanup"] = left
        raise
    progress["accepted"] = True
    try:
        return _dispatch(meta, rnd, run_dir, rdir, n, task, schema_path, prompt, adapter, timeout_min,
                         model, effort, progress)
    except (StorageError, OSError) as exc:
        return _fail_after_accepted(meta, rnd, run_dir, rdir, n, exc, progress)


def _prepare_round(cfg, run_dir, meta, wcfg, adapter, body, attachment_paths, args, model, effort):
    """建本轮目录、转换附件、写信和 prompt。只改内存里的 meta，不写 meta.json。"""
    task = meta.get("task", "review")
    spec = _task_spec(task)
    schema_path = skill_file(spec["schema"])
    n = len(meta["rounds"]) + 1
    rdir = mailbox.round_dir(run_dir, n)
    paths.check_inside(rdir, run_dir)   # 先确认 rounds/ 和本轮目录没有被链接到 run 目录外面，再创建
    makedirs(rdir)
    rnd = {"n": n, "status": "preparing", "started": now_iso(), "model": model,
           "effort": effort, "attachments": []}
    meta["rounds"].append(rnd)
    new_entries = convert.prepare(
        run_dir, attachment_paths, cfg.get("pandoc_bin"),
        args.track_changes or cfg.get("track_changes") or "all",
        start_index=len(meta["attachments"]) + 1,
    )
    meta["attachments"] += new_entries
    rnd["attachments"] = [e["index"] for e in new_entries]

    mailbox.write_letter(os.path.join(rdir, "request.md"), meta["host"], meta["worker"], body,
                         re_=meta["run_id"], extra={"round": n})
    values = {
        "worker": meta["worker"], "host": meta["host"], "project_dir": meta["project_dir"],
        "language": cfg.get("language") or "简体中文", "role_note": _role_note(wcfg),
        "attachments": convert.describe(meta["attachments"] if n == 1 else new_entries),
        "cleaned_note": _cleaned_note(meta) if n > 1 else "",
        "round": str(n), "request": body.strip(),
    }
    test_template = _test_review_template()
    if test_template:
        rnd["test_template"] = True
    prompt = _render(spec["first"] if n == 1 else spec["next"], values, path=test_template)
    if not adapter.enforces_schema:
        with open(schema_path, encoding="utf-8") as fh:
            schema_text = fh.read().strip()
        prompt += ("\n\n=== 回复格式（必须遵守）===\n最后只输出一个符合下面 JSON Schema 的 JSON 对象，"
                   "不要输出其他文字、不要用 Markdown 包裹。字符串里出现的双引号必须写成 \\\"（包括代码和反引号里的），"
                   "换行写成 \\n。输出前自己检查一遍能否被 JSON 解析。\n" + schema_text + "\n")
    atomic_write_text(os.path.join(rdir, "prompt.md"), prompt)
    return rnd, rdir, n, task, schema_path, prompt, new_entries


_STAGE_NOTES = {
    # progress["stage"] → 执行方实际进行到哪一步（accepted 只说明桥接层收下了任务）
    None: "执行方还没有启动",
    "launching": "执行方可能没有启动（打开本轮日志或启动进程时出错）",
    "running": "执行方已经启动并收到任务",
    "finished": "执行方已经跑完这一轮",
}


def _fail_after_accepted(meta, rnd, run_dir, rdir, n, exc, progress):
    """已发 accepted 后写不进数据目录：尽力把这一轮记成失败，并按实际阶段说明执行方的状态。"""
    worker_status = progress.get("worker_status")   # 只有 _evaluate 得出结果后才有
    err = exc if isinstance(exc, StorageError) else storage_error(exc, getattr(exc, "filename", None) or rdir,
                                                                  "after_dispatch")
    detail = err.to_event()
    detail.pop("event", None)
    rnd.update(status="failed", ended=now_iso(), error=detail)
    if worker_status:
        rnd["worker_status"] = worker_status
    meta["status"] = "failed"
    try:
        mailbox.save_meta(run_dir, meta)
        saved = True
    except BridgeError:
        saved = False
    final = {"event": "final", "run_id": meta["run_id"], "round": n, "status": "failed",
             "native_session_id": meta.get("native_session_id"), "error": detail, "evidence": rdir,
             "state_saved": saved, "worker_stage": progress.get("stage"),
             "note": _STAGE_NOTES.get(progress.get("stage"), "执行方状态不明") +
                     "，但桥接层没能把结果完整写进数据目录" +
                     ("" if saved else "；记录里这一轮可能还显示 running")}
    if worker_status:
        final["worker_status"] = worker_status   # 执行方本身的结果（已确定时才有）
    _emit_final(final)
    return EXIT_FAILED


def _test_limits():
    """测试用：AGENT_BRIDGE_TESTING=1 时可以用 AGENT_BRIDGE_TEST_LIMITS="stdout,stderr,frame" 把输出上限改小。"""
    if os.environ.get("AGENT_BRIDGE_TESTING") != "1" or not os.environ.get("AGENT_BRIDGE_TEST_LIMITS"):
        return None
    out, err, frame = (int(x) for x in os.environ["AGENT_BRIDGE_TEST_LIMITS"].split(","))
    return {"stdout": out, "stderr": err, "frame": frame}


def _cleanup_clean(cleanup):
    return bool(cleanup) and cleanup.get("state") in CLEAN_STATES


def _settle_marker(rnd, cleanup, launched):
    """本轮结束（或中断）后处理清理记录：确认没启动或已停干净 → 清除；否则留下，并写明状态。"""
    marker = rnd.get("cleanup_pending")
    if not marker:
        return
    if not launched and not marker.get("pgid"):
        rnd.pop("cleanup_pending")          # 确认执行方没启动
    elif _cleanup_clean(cleanup):
        rnd.pop("cleanup_pending")          # 确认进程组已停
    else:
        marker["state"] = (cleanup or {}).get("state", "unverified")
        if (cleanup or {}).get("detail") == "pipe_held":
            # 进程组已经没了，逃出进程组的进程却还占着管道：进程组号证明不了什么，只能由用户核实后解除
            marker["auto_release"] = False


def _dispatch(meta, rnd, run_dir, rdir, n, task, schema_path, prompt, adapter, timeout_min, model, effort,
              progress):
    expected = meta.get("native_session_id")
    reply_tmp = os.path.join(rdir, "reply.tmp.json")

    save_errors = []

    def on_session_id(sid):
        progress["stage"] = "running"   # 看到本轮的会话事件（首轮或续接都算）：执行方已经启动
        if not meta.get("native_session_id"):
            meta["native_session_id"] = sid
            try:
                mailbox.save_meta(run_dir, meta)
            except StorageError as exc:   # 先记下，跑完后按存储错误报告
                save_errors.append(exc)

    # 清理记录：启动执行方之前先登记（登记不上就不启动）。只有确认没启动、或进程组已停，才清除。
    # 桥接进程在这之后崩溃、或终态写不进去时，下次读到这条记录就按“执行方可能还在运行”处理。
    marker = {"id": secrets.token_hex(4), "round": n, "pgid": None, "leader_pid": None, "leader_started": None,
              "since": now_iso()}
    rnd["cleanup_pending"] = marker
    try:
        mailbox.save_meta(run_dir, meta)
    except BaseException:
        rnd.pop("cleanup_pending", None)    # 没登记上：执行方不会启动，内存里也不留
        raise

    def on_spawn(info):
        progress["stage"] = "running"
        marker.update(info)
        try:
            mailbox.save_meta(run_dir, meta)
        except StorageError as exc:
            save_errors.append(exc)

    observed = {}
    request = RoundRequest(
        prompt=prompt, project_dir=meta["project_dir"], schema_path=schema_path, task=task,
        reply_tmp=reply_tmp, stdout_path=os.path.join(rdir, "stdout.jsonl"),
        stderr_path=os.path.join(rdir, "stderr.log"), timeout_s=int(timeout_min * 60),
        model=model, effort=effort,
        native_session_id=expected, on_session_id=on_session_id, on_spawn=on_spawn,
        limits=_test_limits(), observed=observed,
    )
    progress["stage"] = "launching"
    try:
        result = adapter.run_round(request)
        progress["stage"] = "finished"
    except (StorageError, OSError) as exc:
        _settle_marker(rnd, observed.get("cleanup"), launched=bool(marker.get("pgid")))
        if isinstance(exc, StorageError) or _under(getattr(exc, "filename", None), rdir):
            raise   # 写不了本轮的日志文件：是数据目录的问题，不是执行方启动失败
        result = None
        status, error, reply = "failed", {"code": "launch_failed", "message": f"执行方启动或运行出错：{exc}"}, None
    except Exception as exc:  # 启动或读输出失败：也要写终态并发 final 回执
        _settle_marker(rnd, observed.get("cleanup"), launched=bool(marker.get("pgid")))
        result = None
        status, error, reply = "failed", {"code": "launch_failed", "message": f"执行方启动或运行出错：{exc}"}, None
    except BaseException as exc:  # 被中断（Ctrl+C / SIGTERM）：运行器已停止执行方，写终态后继续退出
        cleanup = observed.get("cleanup")
        _settle_marker(rnd, cleanup, launched=bool(marker.get("pgid")))
        rnd.update(status="interrupted", ended=now_iso(), stop_reason="signal")
        if cleanup:
            rnd["cleanup"] = cleanup
        meta["status"] = "interrupted"
        with contextlib.suppress(BridgeError):
            mailbox.save_meta(run_dir, meta)
        final = {"event": "final", "run_id": meta["run_id"], "round": n, "status": "interrupted",
                 "native_session_id": meta.get("native_session_id"), "evidence": rdir, "stop_reason": "signal"}
        if cleanup:
            final["cleanup"] = cleanup
        if rnd.get("cleanup_pending"):
            final["cleanup_pending"] = rnd["cleanup_pending"]
        with contextlib.suppress(OSError):
            emit(final)
        code = exc.code if isinstance(exc, SystemExit) else EXIT_INTERRUPTED
        raise SystemExit(code) from None  # 已发 final，CLI 不再追加错误行
    cleanup = result.cleanup if result is not None else observed.get("cleanup")
    if result is not None:
        _settle_marker(rnd, cleanup, launched=True)
    if save_errors:
        raise save_errors[0]
    if result is not None:
        status, error, reply = _evaluate(result, expected, reply_tmp, schema_path)
        if status == "completed" and not _cleanup_clean(cleanup):
            # 执行方报告正常完成，但确认不了它的进程都退出了：不发布成功回复
            status, error, reply = "failed", {"code": "termination_unverified",
                                              "message": "确认不了执行方的进程已经全部退出，结果不作为正式回复",
                                              "cleanup": cleanup}, None
        rnd.update(exit_code=result.exit_code, native_session_id=result.native_session_id,
                   stop_reason=result.stop_reason)
        if cleanup:
            rnd["cleanup"] = cleanup
        if result.diagnostics:
            rnd["diagnostics"] = result.diagnostics[-5:]
        if result.warnings:
            rnd["warnings"] = list(result.warnings)
        progress["worker_status"] = status   # 启动失败（result 为 None）不算执行方给出的结果
    rnd.update(status=status, ended=now_iso())
    final = {"event": "final", "run_id": meta["run_id"], "round": n, "status": status,
             "native_session_id": meta.get("native_session_id")}
    if rnd.get("stop_reason"):
        final["stop_reason"] = rnd["stop_reason"]
    if cleanup:
        final["cleanup"] = cleanup
    if rnd.get("cleanup_pending"):
        final["cleanup_pending"] = rnd["cleanup_pending"]
    if rnd.get("warnings"):
        final["warnings"] = rnd["warnings"]
    return _finalize(meta, rnd, run_dir, rdir, status, error, reply, reply_tmp, final)


def _under(path, root):
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False
    path = os.path.realpath(os.fsdecode(path))
    root = os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


def _finalize(meta, rnd, run_dir, rdir, status, error, reply, reply_tmp, final):
    """先发布回复文件，最后保存 meta。show 以 meta 里这一轮的状态为准：meta 没写成 completed，
    已经就位的 reply.json / reply.md 也不算正式结果。"""
    if status == "completed":
        os.replace(reply_tmp, os.path.join(rdir, "reply.json"))
        md_path = os.path.join(rdir, "reply.md")
        atomic_write_text(md_path, render_reply_md(reply, meta, rnd))
        final.update(verdict=reply["verdict"], summary=reply["summary"][:300],
                     issues=len(reply["issues"]), questions=len(reply["questions"]), reply_md=md_path)
    else:
        rnd["error"] = error
        if os.path.exists(reply_tmp):
            os.replace(reply_tmp, os.path.join(rdir, "reply.invalid.json"))
        final.update(error=error, evidence=rdir)
    meta["status"] = status
    mailbox.save_meta(run_dir, meta)
    _emit_final(final)
    return EXIT_OK if status == "completed" else EXIT_FAILED


def _emit_final(final):
    """终态已经写盘后再输出回执。接收端关了（BrokenPipe 等）不能反过来改写已保存的结果；
    主窗口之后用 show / list 仍能读到。"""
    try:
        emit(final)
    except OSError:
        pass


def _evaluate(result, expected, reply_tmp, schema_path):
    if result.session_conflict:
        # adapter 在流里看到了与首个确认 ID 不同的会话 ID（首轮或续接都可能）；冲突 ID 只进诊断
        return "failed", dict({"code": "session_mismatch", "message": "执行方输出里出现了不一致的会话 ID"},
                              **result.session_conflict), None
    if expected and result.native_session_id and result.native_session_id != expected:
        return "failed", {"code": "session_mismatch", "message": "续接得到的会话 ID 与记录不一致",
                          "expected": expected, "got": result.native_session_id}, None
    if result.output_limit:
        return "failed", dict({"code": "output_limit_exceeded", "message": "执行方输出超过上限，已停止"},
                              **result.output_limit), None
    if result.error:
        return "failed", {"code": "reader_failed", "message": result.error}, None
    if result.timed_out:
        return "timeout", {"code": "timeout", "message": "执行方超时，已停止"}, None
    if not result.native_session_id:
        return "failed", {"code": "no_session_id", "message": "没有收到执行方会话 ID",
                          "exit_code": result.exit_code}, None
    if result.exit_code != 0:
        return "failed", {"code": "exit_code", "message": f"执行方退出码 {result.exit_code}",
                          "diagnostics": result.diagnostics[-3:]}, None
    if not result.completed:
        return "failed", {"code": "not_completed", "message": "执行方没有报告本轮正常完成",
                          "diagnostics": result.diagnostics[-3:]}, None
    try:
        size = os.path.getsize(reply_tmp)
    except FileNotFoundError:
        return "failed", {"code": "missing_output", "message": "执行方没有写出回复"}, None
    if size > REPLY_MAX_BYTES:
        return "failed", {"code": "reply_too_large", "message": "回复文件超过上限，不读取",
                          "bytes": size, "limit_bytes": REPLY_MAX_BYTES}, None
    try:
        with open(reply_tmp, encoding="utf-8") as fh:
            reply = json.load(fh)
    except FileNotFoundError:
        return "failed", {"code": "missing_output", "message": "执行方没有写出回复"}, None
    except ValueError as exc:
        return "failed", {"code": "bad_json", "message": f"回复不是合法 JSON：{exc}"}, None
    with open(schema_path, encoding="utf-8") as fh:
        errors = validate(reply, json.load(fh))
    if errors:
        return "failed", {"code": "schema_invalid", "message": "回复不符合 schema", "errors": errors[:10]}, None
    return "completed", None, reply


def _bound_run(data_dir, sessions, key, worker, task, unverified=None, cfg=None):
    """当前对话在这个执行方、这个任务类型上绑定的 run。兼容 0.1.0 的旧键（只有会话 ID）。
    派发前就失败（not_dispatched）的 run 不算。无法确认归属的旧绑定放进 unverified（如果传了）。"""
    if not key:
        return None
    found = []
    new, legacy = bindings_for(sessions["bindings"], key, HISTORIC_TASKS, verify=run_session_verifier(data_dir),
                               unverified=found)
    if unverified is not None:
        unverified.extend(u for u in found if (u["worker"], u["task"]) == (worker, task))
    candidates = ([new[(worker, task)]] if (worker, task) in new else []) + legacy
    for run_id in candidates:
        try:
            meta = mailbox.load_meta(mailbox.run_path(data_dir, run_id))
        except BridgeError:
            if run_id in legacy:
                continue
            return run_id   # 读不了的新格式绑定：仍当作已绑定，交给后续命令报出具体错误
        if _not_dispatched(meta) or meta.get("status") == "preparing" or resume_blocker(meta, cfg):
            continue   # 没派发成功、登记没完整提交、或已经续接不了的 run（写入任务、已移除或改绑的执行方）都不算
        if run_id in legacy and (meta.get("worker") != worker or meta.get("task", "review") != task):
            continue
        return run_id
    return None


def run_session_verifier(data_dir):
    """给 bindings_for 用：读 run 记录里的 host_session（读不到返回 None）。"""
    def verify(run_id):
        try:
            return mailbox.load_meta(mailbox.run_path(data_dir, run_id)).get("host_session")
        except BridgeError:
            return None
    return verify


def _cleaned_note(meta):
    cleaned = [e for e in meta.get("attachments", []) if e.get("status") == "cleaned"]
    if not cleaned:
        return ""
    names = "、".join(os.path.basename(e["source"]) for e in cleaned)
    return f"注意：之前轮次的附件副本已被清理（{names}）。如果需要它们的内容，请在 questions 里请用户重新提供。\n"


def _check_same_worker(meta, wcfg, worker):
    """续接时执行方背后的实现不能变：adapter 变了、或（新 run 记了 agent 时）agent 变了 → worker_changed。
    旧 run 没有 agent 字段：只比较 adapter，也不回填（启动时没确认过的身份不写成历史事实）。"""
    current_agent = worker_agent(wcfg, worker)
    if wcfg.get("adapter") != meta.get("adapter") or \
            (meta.get("agent") and meta.get("agent") != current_agent):
        raise BridgeError("worker_changed", "这个 run 的执行方实现与当前配置不一致，不能续接；请问用户是否新开",
                          run_adapter=meta.get("adapter"), current_adapter=wcfg.get("adapter"),
                          run_agent=meta.get("agent"), current_agent=current_agent)


# ---------------------------------------------------------------- 清理记录 / 目录锁

def _pending(meta):
    rounds = meta.get("rounds", [])
    return [r for r in rounds if isinstance(r, dict) and isinstance(r.get("cleanup_pending"), dict)] \
        if isinstance(rounds, list) else []


def _marker_view(meta, rnd):
    m = rnd["cleanup_pending"]
    return {"run_id": meta["run_id"], "marker": m.get("id"), "round": rnd.get("n"), "pgid": m.get("pgid"),
            "leader_pid": m.get("leader_pid"), "leader_started": m.get("leader_started"),
            "state": m.get("state", "running"), "since": m.get("since"), "task": meta.get("task", "review"),
            "project_dir": meta.get("project_dir"),
            "auto_release": bool(m.get("pgid")) and m.get("auto_release") is not False
                            and meta.get("task") != "implement"}


def _auto_release(meta):
    """只查询、不发信号：记录的进程组已不存在，或只剩僵尸 → 清除标记。领头 PID 和启动时间只用于诊断。
    返回是否有改动。没有进程组证据（pgid 为空）、查询失败、仍有活进程时保留。
    写入任务的标记不自动解除：进程组没了证明不了逃出进程组的子进程也停了（它们可能还在改文件），
    只能由用户核实后 release。"""
    changed = False
    if meta.get("task") == "implement":
        return False
    for rnd in _pending(meta):
        marker = rnd["cleanup_pending"]
        if not marker.get("pgid") or marker.get("auto_release") is False:
            continue
        state = group_state(marker["pgid"])
        if state in CLEAN_STATES:
            rnd["cleanup_released"] = {"id": marker.get("id"), "at": now_iso(), "by": "auto", "state": state,
                                       "pgid": marker["pgid"]}
            rnd.pop("cleanup_pending")
            changed = True
    return changed


def _check_markers(run_dir, meta):
    """持 run 锁时调用：自动复核这个 run 的清理记录，复核不了就拒绝（退出码 3）。"""
    if not _pending(meta):
        return
    if _auto_release(meta):
        mailbox.save_meta(run_dir, meta)
    left = _pending(meta)
    if left:
        raise NeedsUser("cleanup_unconfirmed",
                        "这个 run 上一次运行的执行方进程没能确认已经退出，可能还在运行；不能续接。请让用户核实"
                        "（例如 ps -o pid,pgid,command -g <pgid>），确认已停止后运行 agent-bridge release --run <run_id> --marker <标记>",
                        run_id=meta["run_id"], markers=[_marker_view(meta, r) for r in left])


def _same_project(a, b):
    """同一个项目目录：字符串相同，或（都存在时）是同一个目录（大小写别名等）。"""
    return a == b or (isinstance(a, str) and isinstance(b, str) and paths.same_dir(a, b))


def release(data_dir, run_id, marker_id):
    """用户核实后人工解除清理记录。标记 ID 必须匹配（迟到的 release 不会清掉之后新生成的标记）。"""
    run_dir = mailbox.run_path(data_dir, run_id)
    meta = mailbox.load_meta(run_dir)
    with file_lock(mailbox.run_lock(run_dir), blocking=False):
        meta = mailbox.load_meta(run_dir)
        for rnd in meta.get("rounds", []):
            marker = rnd.get("cleanup_pending")
            if marker and marker.get("id") == marker_id:
                rnd["cleanup_released"] = {"id": marker_id, "at": now_iso(), "by": "user", "pgid": marker.get("pgid"),
                                           "state_at_release": group_state(marker["pgid"]) if marker.get("pgid")
                                           else None}
                rnd.pop("cleanup_pending")
                mailbox.save_meta(run_dir, meta)
                out = {"event": "released", "run_id": run_id, "marker": marker_id, "round": rnd.get("n"),
                       "pending": [_marker_view(meta, r) for r in _pending(meta)]}
                emit(out)
                return out
            released = rnd.get("cleanup_released") or {}
            if released.get("id") == marker_id:
                out = {"event": "released", "run_id": run_id, "marker": marker_id, "already": True,
                       "pending": [_marker_view(meta, r) for r in _pending(meta)]}
                emit(out)
                return out
    raise BridgeError("marker_not_found", f"这个 run 没有标记 {marker_id}", run_id=run_id,
                      pending=[_marker_view(meta, r) for r in _pending(meta)])


def _check_owner(meta, sessions, host):
    owner = run_owner(meta, binding_hosts(sessions["bindings"]).get(meta["run_id"], ()))
    if owner["conflict"] or not owner["host"]:
        raise NeedsUser("host_unknown",
                        "无法确定这个 run 属于哪个主窗口（记录缺失或互相矛盾），不能自动续接；"
                        "请把证据告诉用户，由用户决定回原窗口续接还是新开",
                        run_id=meta["run_id"], current_host=host, evidence=owner["evidence"])
    if owner["host"] != host:
        raise NeedsUser("host_mismatch",
                        f"这个 run 属于主窗口 {owner['host']}，当前是 {host}，不支持跨主窗口续接；"
                        "请回原窗口续接，或问过用户后在当前窗口新开（send --new）",
                        run_id=meta["run_id"], run_host=owner["host"], current_host=host)
    return owner


def _recent_runs(data_dir, project, worker, task, hours, cfg, exclude_key, host=None, bound=None, exclude_run=None):
    """同项目、同执行方、同任务、同一主窗口（归属明确）最近的 run。"""
    cutoff = now().timestamp() - hours * 3600
    found = []
    for meta in mailbox.iter_metas(data_dir):
        created = parse_iso(meta.get("created"))
        if not created or created.timestamp() < cutoff:
            continue
        if meta.get("worker") != worker or meta.get("task", "review") != task \
                or not _same_project(meta.get("project_dir"), project):   # 旧记录可能存的是大小写别名
            continue
        if exclude_key and meta.get("host_session") == exclude_key:
            continue
        if _not_dispatched(meta) or meta.get("status") == "preparing" or meta.get("run_id") == exclude_run \
                or resume_blocker(meta, cfg):
            continue   # 没派发成功、还在准备、就是本次的 run、或不能再续接的历史 run：都不当候选
        owner = run_owner(meta, (bound or {}).get(meta.get("run_id"), ()))
        if host and (owner["conflict"] or owner["host"] != host):
            continue
        found.append(mailbox.summarize(meta, owner))
    return found[:5]


# ---------------------------------------------------------------- clean

def _ended(meta):
    times = [parse_iso(r.get("ended")) for r in meta.get("rounds", []) if r.get("ended")]
    times = [t for t in times if t] or [parse_iso(meta.get("created")) or now()]
    return max(times)


def clean(data_dir, older_than_days=None, run_id=None, dry_run=False, quiet=False):
    """只删附件副本（inputs/）；会话绑定、状态、回执全部保留。"""
    if older_than_days is not None and not (0 <= older_than_days < float("inf")):
        raise BridgeError("bad_argument", "清理期限必须是有限的非负数")
    metas = [mailbox.load_meta(mailbox.run_path(data_dir, run_id))] if run_id else mailbox.iter_metas(data_dir)
    cutoff = now().timestamp() - older_than_days * 86400 if older_than_days is not None else None
    cleaned, skipped = [], []
    for meta in metas:
        run_dir = os.path.join(mailbox.runs_root(data_dir), meta["run_id"])
        inputs = os.path.join(run_dir, "inputs")
        if not os.path.isdir(inputs):
            continue
        if _pending(meta):   # 执行方进程没能确认已退出：可能还在读附件副本
            skipped.append({"run_id": meta["run_id"], "reason": "cleanup_pending"})
            continue
        if meta.get("status") in mailbox.ACTIVE_STATES:
            skipped.append({"run_id": meta["run_id"], "reason": "running"})
            continue
        if cutoff is not None and _ended(meta).timestamp() > cutoff:
            continue
        if dry_run:
            cleaned.append({"run_id": meta["run_id"], "inputs": inputs, "dry_run": True})
            continue
        try:
            with file_lock(mailbox.run_lock(run_dir), blocking=False):
                meta = mailbox.load_meta(run_dir)  # 持锁后重新检查：扫描后可能刚跑完一轮
                if not os.path.isdir(inputs) or meta.get("status") in mailbox.ACTIVE_STATES or _pending(meta):
                    continue
                if cutoff is not None and _ended(meta).timestamp() > cutoff:
                    continue
                shutil.rmtree(inputs)
                for entry in meta.get("attachments", []):
                    if entry.get("copy"):
                        entry.update(status="cleaned", cleaned=now_iso())
                mailbox.save_meta(run_dir, meta)
        except LockBusy:   # 只有锁竞争才算“忙”；没权限等存储错误照常报出来
            skipped.append({"run_id": meta["run_id"], "reason": "busy"})
            continue
        cleaned.append({"run_id": meta["run_id"], "inputs": inputs})
    result = {"event": "cleaned", "cleaned": cleaned, "skipped": skipped,
              "note": "只删除了附件副本；已发给执行方的内容留在它的会话历史里，原文件未动"}
    if not quiet:
        emit(result)
    return result

