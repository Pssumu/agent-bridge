"""send / resume / clean 的核心流程。

不变量：
- send 是“新话题”入口：会话已绑定、或同项目同执行方最近有别的对话的 run → needs_user，不派发。
- 一轮只有在 退出码 0 + turn.completed + 回复通过 schema 校验 时才算完成。
- 失败只记录证据，不自动重试。
"""

import json
import os
import shutil

from . import convert, mailbox
from .adapters import get_adapter
from .adapters.base import RoundRequest
from .config import check_not_self, skill_file, worker_config
from .errors import EXIT_FAILED, EXIT_INTERRUPTED, EXIT_OK, BridgeError, NeedsUser
from .fsutil import atomic_write_text, file_lock, now, now_iso, parse_iso
from .hosts import binding_hosts, resolve_host, run_owner
from .receipt import emit, render_reply_md
from .sessions import SessionStore, binding_key, host_key
from .validate import validate

# 任务类型：schema 和开场白模板。新增任务类型在这里登记，并在 adapter.tasks 里声明支持。
TASKS = {
    "review": {"schema": "schemas/review.schema.json",
               "first": "review-preamble.md", "next": "review-followup.md"},
    "implement": {"schema": "schemas/implement.schema.json",
                  "first": "implement-preamble.md", "next": "implement-followup.md"},
}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}


def _task_spec(task):
    spec = TASKS.get(task)
    if not spec:
        raise BridgeError("unknown_task", f"不支持的任务类型：{task}", supported=sorted(TASKS))
    return spec


def _snapshot(root):
    """记录目录里每个文件的大小和修改时间，用于核对执行方实际改了什么（不信任它的自述）。"""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            snap[os.path.relpath(path, root)] = (st.st_size, st.st_mtime_ns)
    return snap


def _diff_snapshots(before, after):
    return {
        "added": sorted(set(after) - set(before)),
        "modified": sorted(k for k in set(after) & set(before) if after[k] != before[k]),
        "deleted": sorted(set(before) - set(after)),
    }


def _render(template_name, values):
    with open(skill_file("templates", template_name), encoding="utf-8") as fh:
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

def send(cfg, data_dir, args):
    host = resolve_host(args.host)
    worker, wcfg = worker_config(cfg, args.worker, host)
    check_not_self(host, worker, wcfg)
    adapter = get_adapter(wcfg)
    problems = adapter.check()
    if problems:
        raise BridgeError("worker_unavailable", "执行方不可用，请检查配置或重新 setup", problems=problems)
    project = _project_dir(args.project)
    task = args.task or "review"
    _task_spec(task)
    if task not in adapter.tasks:
        raise BridgeError("unsupported_task", f"执行方 {worker} 不支持 {task} 任务", supported=list(adapter.tasks))
    if task == "implement" and project in (os.path.realpath(os.path.expanduser("~")), "/"):
        raise BridgeError("bad_argument", "写入任务不能把整个主目录或根目录作为可写目录")
    _timeout_minutes(cfg, args)
    body = _read_request(args.request_file)
    attachments = convert.check_readable(args.attach or [], cfg.get("pandoc_bin"))
    key = host_key(host, args.host_session)
    bkey = binding_key(key, worker, task)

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
    with store.locked() as sessions:
        bound = _bound_run(data_dir, sessions, key, worker, task)
        if bound and not args.new:
            raise NeedsUser(
                "binding_exists",
                "当前对话已经有一个话题；续接请用 resume，确认要新开请问过用户后加 --new",
                run_id=bound,
            )
        hours = cfg.get("recent_hours") or 0
        if not args.new and hours > 0:
            recent = _recent_runs(data_dir, project, worker, task, hours, exclude_key=key,
                                  host=host, bound=binding_hosts(sessions["bindings"]))
            if recent:
                raise NeedsUser(
                    "recent_runs",
                    f"这个项目最近 {hours} 小时内有同一主窗口（{host}）别的对话的 {worker} 话题；请问用户接哪一个（resume）或新开（--new）",
                    runs=recent,
                )
        meta = {
            "title": title,
            "task": task,
            "host": host,
            "host_session": key,
            "worker": worker,
            "adapter": wcfg.get("adapter"),
            "project_dir": project,
            "native_session_id": None,
            "model": _effective(args.model, wcfg.get("model")),
            "effort": _effective(args.effort, wcfg.get("effort")),
            "status": "accepted",
            "attachments": [],
            "rounds": [],
        }
        run_id, run_dir, meta = mailbox.create_run(data_dir, title, meta)
        SessionStore.bind(sessions, bkey, run_id)

    with file_lock(mailbox.run_lock(run_dir), blocking=False):
        return _execute(cfg, data_dir, run_dir, meta, wcfg, adapter, body, attachments, args,
                        meta.get("model"), meta.get("effort"))


def resume(cfg, data_dir, args):
    run_dir = mailbox.run_path(data_dir, args.run)
    meta = mailbox.load_meta(run_dir)
    host = resolve_host(args.host)
    worker, wcfg = worker_config(cfg, meta["worker"])
    if wcfg.get("adapter") != meta.get("adapter"):
        raise BridgeError("worker_changed", "这个 run 的执行方类型与当前配置不一致", run_adapter=meta.get("adapter"))
    adapter = get_adapter(wcfg)
    problems = adapter.check()
    if problems:
        raise BridgeError("worker_unavailable", "执行方不可用，请检查配置或重新 setup", problems=problems)
    if meta.get("task", "review") not in adapter.tasks:
        raise BridgeError("unsupported_task", f"执行方 {worker} 不支持 {meta.get('task')} 任务")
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

    with file_lock(mailbox.run_lock(run_dir), blocking=False):
        meta = mailbox.load_meta(run_dir)
        with SessionStore(data_dir).locked() as sessions:
            # 用持锁的同一份快照先判定归属、再写绑定；不一致就抛出（locked() 不会回写，meta 也没保存）
            _check_owner(meta, sessions, host)
            check_not_self(host, worker, wcfg)   # 放在归属判定之后：跨主窗口时先报 host_mismatch，更有用
            if key:
                SessionStore.bind(sessions, binding_key(key, meta["worker"], meta.get("task", "review")),
                                  meta["run_id"])
                legacy = sessions["bindings"].get(key)
                if legacy and legacy.get("run_id") == meta["run_id"]:
                    del sessions["bindings"][key]   # 旧键迁移到新键，避免 find 重复列出
        if not meta.get("host"):
            meta["host"] = host   # 旧记录缺 host：归属已经确认，补上
        if key:
            meta["host_session"] = key
        if meta.get("status") in mailbox.ACTIVE_STATES:
            # 上一轮在运行中崩溃（锁已释放）：标记中断，不重发上一轮。
            for rnd in meta["rounds"]:
                if rnd.get("status") in mailbox.ACTIVE_STATES:
                    rnd.update(status="interrupted", ended=now_iso())
        meta["status"] = "accepted"
        mailbox.save_meta(run_dir, meta)
        # 默认沿用首轮（meta 顶层）的模型；单次覆盖只作用于这一轮，不改默认。
        model = _effective(args.model, meta.get("model"))
        effort = _effective(args.effort, meta.get("effort"))
        return _execute(cfg, data_dir, run_dir, meta, wcfg, adapter, body, attachments, args, model, effort)


def _execute(cfg, data_dir, run_dir, meta, wcfg, adapter, body, attachment_paths, args, model, effort):
    task = meta.get("task", "review")
    spec = _task_spec(task)
    schema_path = skill_file(spec["schema"])
    n = len(meta["rounds"]) + 1
    rdir = mailbox.round_dir(run_dir, n)
    os.makedirs(rdir, exist_ok=True)
    rnd = {"n": n, "status": "accepted", "started": now_iso(), "model": model,
           "effort": effort, "attachments": []}
    meta["rounds"].append(rnd)
    try:
        new_entries = convert.prepare(
            run_dir, attachment_paths, cfg.get("pandoc_bin"),
            args.track_changes or cfg.get("track_changes") or "all",
            start_index=len(meta["attachments"]) + 1,
        )
    except BridgeError as exc:
        rnd.update(status="failed", ended=now_iso(), error=exc.to_event())
        meta["status"] = "failed"
        mailbox.save_meta(run_dir, meta)
        raise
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
    prompt = _render(spec["first"] if n == 1 else spec["next"], values)
    if not getattr(adapter, "enforces_schema", True):
        with open(schema_path, encoding="utf-8") as fh:
            schema_text = fh.read().strip()
        prompt += ("\n\n=== 回复格式（必须遵守）===\n最后只输出一个符合下面 JSON Schema 的 JSON 对象，"
                   "不要输出其他文字、不要用 Markdown 包裹。字符串里出现的双引号必须写成 \\\"（包括代码和反引号里的），"
                   "换行写成 \\n。输出前自己检查一遍能否被 JSON 解析。\n" + schema_text + "\n")
    atomic_write_text(os.path.join(rdir, "prompt.md"), prompt)

    rnd["status"] = "running"
    meta["status"] = "running"
    mailbox.save_meta(run_dir, meta)
    timeout_min = _timeout_minutes(cfg, args)
    emit({
        "event": "accepted", "run_id": meta["run_id"], "round": n, "worker": meta["worker"], "task": task,
        "model": model, "effort": effort, "run_dir": run_dir,
        "timeout_minutes": timeout_min,
        "warnings": [w for e in new_entries for w in e.get("warnings", [])][:5],
    })

    expected = meta.get("native_session_id")
    reply_tmp = os.path.join(rdir, "reply.tmp.json")

    def on_session_id(sid):
        if not meta.get("native_session_id"):
            meta["native_session_id"] = sid
            mailbox.save_meta(run_dir, meta)

    request = RoundRequest(
        prompt=prompt, project_dir=meta["project_dir"], schema_path=schema_path, task=task,
        reply_tmp=reply_tmp, stdout_path=os.path.join(rdir, "stdout.jsonl"),
        stderr_path=os.path.join(rdir, "stderr.log"), timeout_s=int(timeout_min * 60),
        model=model, effort=effort,
        native_session_id=expected, on_session_id=on_session_id,
    )
    before = _snapshot(meta["project_dir"]) if task == "implement" else None
    try:
        result = adapter.run_round(request)
    except Exception as exc:  # 启动或读输出失败：也要写终态并发 final 回执
        result = None
        status, error, reply = "failed", {"code": "launch_failed", "message": f"执行方启动或运行出错：{exc}"}, None
    except BaseException as exc:  # 被中断（Ctrl+C / SIGTERM）：写终态后继续退出
        rnd.update(status="interrupted", ended=now_iso())
        if before is not None:
            try:
                rnd["changes"] = _diff_snapshots(before, _snapshot(meta["project_dir"]))
            except OSError:
                pass
        meta["status"] = "interrupted"
        mailbox.save_meta(run_dir, meta)
        emit({"event": "final", "run_id": meta["run_id"], "round": n, "status": "interrupted",
              "native_session_id": meta.get("native_session_id"), "evidence": rdir})
        code = exc.code if isinstance(exc, SystemExit) else EXIT_INTERRUPTED
        raise SystemExit(code) from None  # 已发 final，CLI 不再追加错误行
    changes = _diff_snapshots(before, _snapshot(meta["project_dir"])) if before is not None else None
    if changes is not None:
        rnd["changes"] = changes   # 桥接层实测的改动，以此为准
    if result is not None:
        status, error, reply = _evaluate(result, expected, reply_tmp, schema_path)
        rnd.update(exit_code=result.exit_code, native_session_id=result.native_session_id)
        if result.diagnostics:
            rnd["diagnostics"] = result.diagnostics[-5:]
    rnd.update(status=status, ended=now_iso())
    final = {"event": "final", "run_id": meta["run_id"], "round": n, "status": status,
             "native_session_id": meta.get("native_session_id")}
    if status == "completed":
        os.replace(reply_tmp, os.path.join(rdir, "reply.json"))
        md_path = os.path.join(rdir, "reply.md")
        atomic_write_text(md_path, render_reply_md(reply, meta, rnd))
        if task == "review":
            final.update(verdict=reply["verdict"], summary=reply["summary"][:300],
                         issues=len(reply["issues"]), questions=len(reply["questions"]), reply_md=md_path)
        else:
            final.update(result=reply["status"], summary=reply["summary"][:300],
                         questions=len(reply["questions"]), reply_md=md_path)
    else:
        rnd["error"] = error
        if os.path.exists(reply_tmp):
            os.replace(reply_tmp, os.path.join(rdir, "reply.invalid.json"))
        final.update(error=error, evidence=rdir)
    if changes is not None:
        final["changes"] = changes   # 成功或失败都附上：写入任务失败时也要知道改了什么
    meta["status"] = status
    mailbox.save_meta(run_dir, meta)
    emit(final)
    return EXIT_OK if status == "completed" else EXIT_FAILED


def _evaluate(result, expected, reply_tmp, schema_path):
    if result.session_conflict:
        # adapter 在流里看到了与首个确认 ID 不同的会话 ID（首轮或续接都可能）；冲突 ID 只进诊断
        return "failed", dict({"code": "session_mismatch", "message": "执行方输出里出现了不一致的会话 ID"},
                              **result.session_conflict), None
    if expected and result.native_session_id and result.native_session_id != expected:
        return "failed", {"code": "session_mismatch", "message": "续接得到的会话 ID 与记录不一致",
                          "expected": expected, "got": result.native_session_id}, None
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


def _bound_run(data_dir, sessions, key, worker, task):
    """当前对话在这个执行方、这个任务类型上绑定的 run。兼容 0.1.0 的旧键（只有会话 ID）。"""
    if not key:
        return None
    bindings = sessions["bindings"]
    hit = bindings.get(binding_key(key, worker, task))
    if hit:
        return hit["run_id"]
    legacy = bindings.get(key)
    if legacy:
        try:
            meta = mailbox.load_meta(mailbox.run_path(data_dir, legacy["run_id"]))
        except BridgeError:
            return None
        if meta.get("worker") == worker and meta.get("task", "review") == task:
            return legacy["run_id"]
    return None


def _cleaned_note(meta):
    cleaned = [e for e in meta.get("attachments", []) if e.get("status") == "cleaned"]
    if not cleaned:
        return ""
    names = "、".join(os.path.basename(e["source"]) for e in cleaned)
    return f"注意：之前轮次的附件副本已被清理（{names}）。如果需要它们的内容，请在 questions 里请用户重新提供。\n"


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


def _recent_runs(data_dir, project, worker, task, hours, exclude_key, host=None, bound=None):
    """同项目、同执行方、同任务、同一主窗口（归属明确）最近的 run。"""
    cutoff = now().timestamp() - hours * 3600
    found = []
    for meta in mailbox.iter_metas(data_dir):
        created = parse_iso(meta.get("created"))
        if not created or created.timestamp() < cutoff:
            continue
        if meta.get("project_dir") != project or meta.get("worker") != worker \
                or meta.get("task", "review") != task:
            continue
        if exclude_key and meta.get("host_session") == exclude_key:
            continue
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
                if not os.path.isdir(inputs) or meta.get("status") in mailbox.ACTIVE_STATES:
                    continue
                if cutoff is not None and _ended(meta).timestamp() > cutoff:
                    continue
                shutil.rmtree(inputs)
                for entry in meta.get("attachments", []):
                    if entry.get("copy"):
                        entry.update(status="cleaned", cleaned=now_iso())
                mailbox.save_meta(run_dir, meta)
        except BridgeError:
            skipped.append({"run_id": meta["run_id"], "reason": "busy"})
            continue
        cleaned.append({"run_id": meta["run_id"], "inputs": inputs})
    result = {"event": "cleaned", "cleaned": cleaned, "skipped": skipped,
              "note": "只删除了附件副本；已发给执行方的内容留在它的会话历史里，原文件未动"}
    if not quiet:
        emit(result)
    return result

