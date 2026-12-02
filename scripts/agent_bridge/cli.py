"""命令行入口。所有命令输出 JSON 行（show 默认输出 Markdown）。退出码见 errors.py。"""

import argparse
import os
import signal
import sys
import tempfile

from . import __version__, capabilities, core, mailbox
from .adapters import get_adapter
from .config import load_config, resolve_data_dir
from .fsutil import read_json
from .errors import EXIT_FAILED, EXIT_OK, BridgeError, StorageError, storage_error
from .hosts import binding_hosts, default_host_warning, resolve_host, run_owner
from .receipt import emit
from .sessions import SessionStore, bindings_for, host_key


class _Once(argparse.Action):
    """只能给一次的参数（如 --project）：重复给出时记下来，由 main 报 bad_argument（未派发）。"""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            namespace._repeated = sorted(set(getattr(namespace, "_repeated", []) + [option_string]))
        setattr(namespace, self.dest, values)


def _round_opts(p):
    p.add_argument("--request-file", required=True, help="请求正文（Markdown）文件")
    p.add_argument("--attach", action="append", help="附件，可重复")
    p.add_argument("--model", help="本次使用的模型（覆盖默认）")
    p.add_argument("--effort", help="本次使用的推理强度（覆盖默认）")
    p.add_argument("--host", help="主窗口 agent 名称（claude / codex；默认取 AGENT_BRIDGE_HOST，再默认 claude）")
    p.add_argument("--host-session", help="主窗口会话 ID")
    p.add_argument("--timeout-minutes", type=float)
    p.add_argument("--track-changes", choices=["all", "accept", "reject"], help="docx 修订处理方式")
    p.add_argument("--require", action="append", choices=list(capabilities.CAPS),
                   help="要求执行方具备的能力（可重复）；不可用就拒绝派发，不悄悄降级")
    p.add_argument("--network-rounds", type=int, help="按轮联网的轮数（本版不支持，会被拒绝；0.6.3 开放）")


def build_parser():
    ap = argparse.ArgumentParser(prog="agent-bridge", description="主窗口 agent ↔ 执行方 agent 的本机信箱")
    ap.add_argument("--version", action="version", version=f"agent-bridge {__version__}")
    ap.add_argument("--data-dir", help="数据目录（覆盖环境变量和配置）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("send", help="新话题：派发第一轮")
    p.add_argument("--worker", help="执行方（默认用配置里的 default_worker）")
    p.add_argument("--project", required=True, action=_Once, help="项目目录（执行方的工作目录，只能给一个）")
    p.add_argument("--title", help="话题标题（默认取请求第一行）")
    p.add_argument("--new", action="store_true", help="用户已确认新开话题")
    p.add_argument("--level", choices=list(capabilities.LEVELS),
                   help="权限级别（必填）：review=只读审核（本版唯一的级别）")
    p.add_argument("--task", choices=list(core.TASKS), help="旧参数：可以不写；写了必须和 --level 对应")
    _round_opts(p)

    p = sub.add_parser("resume", help="续接同一话题，新增一轮")
    p.add_argument("--run", required=True)
    p.add_argument("--project", action=_Once, help="可选：核对项目目录")
    p.add_argument("--level", choices=list(capabilities.LEVELS), help="可选：核对级别（续接沿用 run 的级别，不能改）")
    _round_opts(p)

    p = sub.add_parser("show", help="查看回复")
    p.add_argument("--run", required=True)
    p.add_argument("--round", type=int, help="默认最后一轮")
    p.add_argument("--json", action="store_true", help="输出 meta 和回复 JSON")

    p = sub.add_parser("list", help="列出 run")
    p.add_argument("--project")
    p.add_argument("--limit", type=int, default=10)

    p = sub.add_parser("find", help="按主窗口会话 ID 查绑定的 run")
    p.add_argument("--host", help="主窗口 agent 名称（同 send）")
    p.add_argument("--host-session", help="主窗口会话 ID；没有时请改用 list --project")

    p = sub.add_parser("release", help="用户核实执行方进程已停止后，解除 run 的清理记录")
    p.add_argument("--run", required=True)
    p.add_argument("--marker", required=True, help="cleanup_unconfirmed 回执里的标记 ID")

    p = sub.add_parser("clean", help="清理附件副本（只删 inputs/）")
    p.add_argument("--older-than", help="例如 30d；不写则清理所有已结束 run 的附件")
    p.add_argument("--run")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("setup", help="首次部署 / 重新设置")
    p.add_argument("--detect", action="store_true", help="只探测环境并输出 JSON，不写配置")
    p.add_argument("--no-models", action="store_true", help="探测时跳过模型发现（install.sh --check 用）")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--force", action="store_true", help="覆盖已有配置")
    p.add_argument("--data-dir", default=argparse.SUPPRESS, help="写进配置的数据目录")
    p.add_argument("--main-agents", type=lambda s: [x.strip() for x in s.split(",") if x.strip()])
    p.add_argument("--workers", type=lambda s: [x.strip() for x in s.split(",") if x.strip()])
    p.add_argument("--remove-worker", action="append", help="从配置里删掉这个执行方（可重复），例如 0.6.1 移除的 opencode")
    p.add_argument("--default-worker")
    p.add_argument("--default-worker-by-host", action="append",
                   help="按主窗口的默认执行方：主窗口=执行方（如 codex=claude），可重复")
    p.add_argument("--bin", action="append", help="执行方路径：名称=路径")
    p.add_argument("--adapter", action="append", help="执行方使用的 adapter：名称=adapter（如 deepseek=dsh）")
    p.add_argument("--model", action="append", help="默认模型：名称=模型")
    p.add_argument("--effort", action="append", help="默认推理强度：名称=强度")
    p.add_argument("--role", action="append", help="分工说明：名称=文字")
    p.add_argument("--cleanup", choices=["manual", "auto"])
    p.add_argument("--keep-days", type=int)
    p.add_argument("--timeout-minutes", type=int)
    p.add_argument("--recent-hours", type=int)
    p.add_argument("--pandoc")

    sub.add_parser("doctor", help="检查配置和执行方是否可用")
    return ap


def _days(text):
    if text is None:
        return None
    text = text.strip().lower().rstrip("d")
    try:
        return float(text)
    except ValueError:
        raise BridgeError("bad_argument", "--older-than 写成 30d 这样的格式") from None


def _show(data_dir, args):
    """只有 meta 里这一轮已提交为 completed，才展示正式回复。
    meta 没写成 completed 时，即使 reply.json / reply.md 已经就位（写结果时中途失败），也只展示状态和证据。"""
    run_dir = mailbox.run_path(data_dir, args.run)
    meta = mailbox.load_meta(run_dir)
    if not meta["rounds"]:
        raise BridgeError("no_rounds", "这个 run 还没有轮次")
    n = args.round or meta["rounds"][-1]["n"]
    rdir = mailbox.round_dir(run_dir, n)
    rnd = next((r for r in meta["rounds"] if r["n"] == n), None)
    if rnd is None:
        raise BridgeError("bad_argument", f"这个 run 没有第 {n} 轮", rounds=len(meta["rounds"]))
    committed = rnd.get("status") == "completed"
    md = os.path.join(rdir, "reply.md")
    # 回复文件在、但这一轮没有被确认完成：只给路径，不能当正式结果
    unconfirmed = [] if committed else [p for p in (os.path.join(rdir, "reply.json"), md) if os.path.exists(p)]
    if args.json:
        reply = None
        reply_path = os.path.join(rdir, "reply.json")
        if committed and os.path.exists(reply_path):
            reply = read_json(reply_path)
        out = {"event": "show", "meta": meta, "round": n, "reply": reply, "evidence": rdir}
        if unconfirmed:
            out["unconfirmed_reply"] = unconfirmed
        emit(out)
        return EXIT_OK if committed or rnd.get("status") in mailbox.ACTIVE_STATES else EXIT_FAILED
    if committed and os.path.exists(md):
        with open(md, encoding="utf-8") as fh:
            sys.stdout.write(fh.read())
        return EXIT_OK
    out = {"event": "show", "run_id": meta["run_id"], "round": n, "status": rnd.get("status"),
           "error": rnd.get("error"), "evidence": rdir}
    if unconfirmed:
        out["unconfirmed_reply"] = unconfirmed
    emit(out)
    return EXIT_OK if rnd.get("status") in mailbox.ACTIVE_STATES else EXIT_FAILED


def _find(cfg, data_dir, args):
    """当前对话绑定的 run。同一 (执行方, 任务) 优先用新格式键（host:会话#执行方#任务），
    旧键（host:会话，0.1.0）只在对应新键缺失时补位。顶层 run_id 只指向唯一一个可续接（归属当前主窗口）的 run。"""
    host, host_source = resolve_host(args.host)
    key = host_key(host, args.host_session)
    warning = default_host_warning(host_source)
    if not key:
        out = {"event": "find", "host": host, "host_session": None, "runs": [], "run_id": None,
               "hint": "没有可用的会话 ID：请用 list --project <项目目录> 或对话里记下的 run_id，确定不了就问用户"}
        if warning:
            out["warnings"] = [warning]
        emit(out)
        return EXIT_OK
    bindings = SessionStore(data_dir).snapshot()["bindings"]
    bound = binding_hosts(bindings)
    unverified = []
    new, legacy = bindings_for(bindings, key, core.HISTORIC_TASKS, verify=core.run_session_verifier(data_dir),
                               unverified=unverified)
    found = []
    for u in unverified:   # 确认不了归属的旧绑定：列出来供用户核对，但不能直接续接
        found.append({"worker": u["worker"], "task": u["task"], "run_id": u["run_id"], "host": None,
                      "resumable": False, "unverified": u["reason"],
                      "run_host_session": u.get("run_host_session")})
    for run_id in legacy + list(new.values()):
        read_error = None
        try:  # 执行方、任务类型和归属以 run 自己的记录为准
            m = mailbox.load_meta(mailbox.run_path(data_dir, run_id))
        except StorageError as exc:   # 读不了 ≠ 不存在：要让调用方看到
            m, read_error = None, {"code": exc.code, "message": exc.message}
        except BridgeError:
            m = None
        blocker = core.resume_blocker(m, cfg) if m else None
        worker, task = (m.get("worker"), m.get("task", "review")) if m else (None, None)
        if blocker and blocker[0] == "data_corrupt":
            worker = task = None   # 字段类型不对：不拿来当键用，条目照样列出
        if run_id in legacy and new.get((worker, task)) not in (None, run_id):
            continue   # 新键已经覆盖这个 (执行方, 任务)，旧键不再补位
        if any(f["run_id"] == run_id for f in found):
            continue
        owner = run_owner(m, bound.get(run_id, ())) if m else {"host": None, "conflict": False}
        item = {"worker": worker, "task": task, "run_id": run_id, "host": owner["host"],
                "resumable": bool(m) and not blocker and not owner["conflict"] and owner["host"] == host}
        if blocker:   # 写入任务、已移除或改绑的执行方、损坏的记录：列出来供查看，不能续接
            item["not_resumable"] = {"reason": blocker[0], "message": blocker[1]}
        if owner.get("conflict"):
            item["owner_conflict"] = owner["evidence"]
        if read_error:
            item["error"] = read_error
        found.append(item)
    resumable = [f for f in found if f["resumable"]]
    out = {"event": "find", "host": host, "host_session": key, "runs": found,
           "run_id": resumable[0]["run_id"] if len(resumable) == 1 else None}
    if warning:
        out["warnings"] = [warning]
    emit(out)
    return EXIT_OK


def _doctor_levels(adapter, version, preflight=None):
    """每个权限级别的能力判定（capabilities.assess，send / resume 用的是同一个函数）。
    doctor 没有项目目录：派发时才能做的复查（如 Codex 的 MCP 复查）不在这里。"""
    out = {}
    for level in capabilities.LEVELS:
        res = capabilities.assess(adapter, level, version=version, preflight=preflight)
        out[level] = {k: res.get(k) for k in ("supported", "reason", "line", "caps", "verified_on", "evidence", "notes")
                      if res.get(k) is not None}
        if adapter.name == "codex":
            out[level]["dispatch_check"] = "派发时还要在项目目录里复查 MCP"
    return out


def _doctor(cfg, data_dir):
    """按执行方分开显示：静态机制（每个任务靠什么隔离）和动态状态（版本、沙箱预检、当前可用的任务）。
    机制标签不代表当前环境已经验证过。"""
    problems, notes, workers = [], [], {}
    for name, wcfg in (cfg.get("workers") or {}).items():
        entry = {"adapter": wcfg.get("adapter")}
        workers[name] = entry
        try:
            adapter = get_adapter(wcfg)
            entry.update(agent=adapter.agent,
                         isolation={t: s.isolation for t, s in adapter.spec.tasks.items()})
            found = adapter.check()
            problems += [f"{name}: {p}" for p in found]
            if found:
                entry.update(available_tasks=[], version={"status": "not_checked"},
                             levels=_doctor_levels(adapter, None))
                continue
            version = adapter.version_check()
            p = version["probe"]
            vstate = {"ok": "ok", "allowed": "unverified-allowed", "blocked":
                      "probe_failed" if version.get("code") == "version_probe_failed" else "unverified-blocked"}
            entry["version"] = {"status": vstate[version["status"]], "version": p.version, "reason": p.reason or None}
            if version["status"] == "blocked":
                problems.append(f"{name}: [{version['code']}] {version['message']}")
            elif version["status"] == "allowed":
                notes.append(f"{name}: [{version['code']}] {version['message']}")
            pre = adapter.preflight()
            entry["preflight"] = {"code": pre.get("code"), "blocking": bool(pre.get("blocking"))} if pre else "ok"
            if pre and pre.get("blocking"):
                problems.append(f"{name}: [{pre.get('code')}] {pre.get('message')}")
            elif pre:
                notes.append(f"{name}: [{pre.get('code')}] {pre.get('message')}")
            usable = version["status"] != "blocked" and not (pre and pre.get("blocking"))
            entry["available_tasks"] = list(adapter.tasks) if usable else []
            entry["levels"] = _doctor_levels(adapter, version, preflight=pre or None)   # 和 send / resume 同一套判定
        except BridgeError as exc:
            problems.append(f"{name}: {exc.message}")
    pandoc = cfg.get("pandoc_bin")
    if not pandoc or not os.access(pandoc, os.X_OK):
        problems.append(f"pandoc 不可用（docx 附件无法转换）：{pandoc}")
    try:
        os.makedirs(data_dir, exist_ok=True)
        fd, probe = tempfile.mkstemp(dir=data_dir, prefix=".doctor-probe-")  # 独占创建，只删自己的
        os.close(fd)
        os.unlink(probe)
    except OSError as exc:
        problems.append(f"数据目录不可写：{data_dir}（{exc.strerror}）")
    emit({"event": "doctor", "ok": not problems, "problems": problems, "notes": notes, "config_path": cfg["_path"],
          "data_dir": data_dir, "cli": os.path.realpath(sys.argv[0]) if sys.argv and sys.argv[0] else None,
          "version": __version__, "main_agents": cfg.get("main_agents"), "workers": workers,
          "default_worker": cfg.get("default_worker"),
          "default_worker_by_host": cfg.get("default_worker_by_host") or {},
          "timeout_minutes": cfg.get("timeout_minutes"), "cleanup": cfg.get("cleanup")})
    return EXIT_OK if not problems else EXIT_FAILED


def _on_sigterm(_signum, _frame):
    raise SystemExit(143)  # 让 finally / except BaseException 有机会回收执行方进程并写终态


def main(argv=None):
    signal.signal(signal.SIGTERM, _on_sigterm)
    args = build_parser().parse_args(argv)
    try:
        if getattr(args, "_repeated", None):
            raise BridgeError("bad_argument", f"{'、'.join(args._repeated)} 只能给一次",
                              repeated=args._repeated)
        if args.cmd == "setup":
            from . import setup
            emit(setup.run(args))
            return EXIT_OK
        cfg = load_config(required=True)
        data_dir = resolve_data_dir(args.data_dir, cfg)
        if args.cmd == "send":
            return core.send(cfg, data_dir, args)
        if args.cmd == "resume":
            return core.resume(cfg, data_dir, args)
        if args.cmd == "show":
            return _show(data_dir, args)
        if args.cmd == "list":
            project = os.path.realpath(os.path.expanduser(args.project)) if args.project else None
            # 目录存在时按目录身份匹配（大小写别名也能找到）；不存在时按历史路径字符串匹配
            bound = binding_hosts(SessionStore(data_dir).snapshot()["bindings"])
            unreadable = []
            runs = [mailbox.summarize(m, run_owner(m, bound.get(m.get("run_id"), ())))
                    for m in mailbox.iter_metas(data_dir, unreadable)
                    if not project or core._same_project(m.get("project_dir"), project)]
            out = {"event": "list", "data_dir": data_dir, "runs": runs[: args.limit]}
            if unreadable:
                out["unreadable"] = unreadable
            emit(out)
            return EXIT_OK
        if args.cmd == "find":
            return _find(cfg, data_dir, args)
        if args.cmd == "release":
            core.release(data_dir, args.run, args.marker)
            return EXIT_OK
        if args.cmd == "clean":
            core.clean(data_dir, older_than_days=_days(args.older_than), run_id=args.run, dry_run=args.dry_run)
            return EXIT_OK
        if args.cmd == "doctor":
            return _doctor(cfg, data_dir)
    except BridgeError as exc:
        emit(exc.to_event())
        return exc.exit_code
    except OSError as exc:   # 兜底：没被转换的文件错误也给结构化 code，不吐 traceback
        err = storage_error(exc, getattr(exc, "filename", None) or "?", "unknown")
        emit(err.to_event())
        return err.exit_code
    except KeyboardInterrupt:
        emit({"event": "error", "code": "interrupted", "message": "被中断"})
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
