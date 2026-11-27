"""命令行入口。所有命令输出 JSON 行（show 默认输出 Markdown）。退出码见 errors.py。"""

import argparse
import json
import os
import signal
import sys
import tempfile

from . import __version__, core, mailbox
from .adapters import get_adapter
from .config import config_path, load_config, resolve_data_dir
from .errors import EXIT_FAILED, EXIT_OK, BridgeError
from .hosts import binding_hosts, resolve_host, run_owner
from .receipt import emit
from .sessions import SessionStore, host_key


def _round_opts(p):
    p.add_argument("--request-file", required=True, help="请求正文（Markdown）文件")
    p.add_argument("--attach", action="append", help="附件，可重复")
    p.add_argument("--model", help="本次使用的模型（覆盖默认）")
    p.add_argument("--effort", help="本次使用的推理强度（覆盖默认）")
    p.add_argument("--host", help="主窗口 agent 名称（claude / codex；默认取 AGENT_BRIDGE_HOST，再默认 claude）")
    p.add_argument("--host-session", help="主窗口会话 ID")
    p.add_argument("--timeout-minutes", type=float)
    p.add_argument("--track-changes", choices=["all", "accept", "reject"], help="docx 修订处理方式")


def build_parser():
    ap = argparse.ArgumentParser(prog="agent-bridge", description="主窗口 agent ↔ 执行方 agent 的本机信箱")
    ap.add_argument("--version", action="version", version=f"agent-bridge {__version__}")
    ap.add_argument("--data-dir", help="数据目录（覆盖环境变量和配置）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("send", help="新话题：派发第一轮")
    p.add_argument("--worker", help="执行方（默认用配置里的 default_worker）")
    p.add_argument("--project", required=True, help="项目目录（执行方的工作目录）")
    p.add_argument("--title", help="话题标题（默认取请求第一行）")
    p.add_argument("--new", action="store_true", help="用户已确认新开话题")
    p.add_argument("--task", choices=["review", "implement"], default="review",
                   help="review=只读审核（默认）；implement=只能在 --project 目录里写文件（需执行方支持）")
    _round_opts(p)

    p = sub.add_parser("resume", help="续接同一话题，新增一轮")
    p.add_argument("--run", required=True)
    p.add_argument("--project", help="可选：核对项目目录")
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

    p = sub.add_parser("clean", help="清理附件副本（只删 inputs/）")
    p.add_argument("--older-than", help="例如 30d；不写则清理所有已结束 run 的附件")
    p.add_argument("--run")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("setup", help="首次部署 / 重新设置")
    p.add_argument("--detect", action="store_true", help="只探测环境并输出 JSON，不写配置")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--force", action="store_true", help="覆盖已有配置")
    p.add_argument("--data-dir", default=argparse.SUPPRESS, help="写进配置的数据目录")
    p.add_argument("--main-agents", type=lambda s: [x.strip() for x in s.split(",") if x.strip()])
    p.add_argument("--workers", type=lambda s: [x.strip() for x in s.split(",") if x.strip()])
    p.add_argument("--default-worker")
    p.add_argument("--default-worker-by-host", action="append",
                   help="按主窗口的默认执行方：主窗口=执行方（如 codex=claude），可重复")
    p.add_argument("--bin", action="append", help="执行方路径：名称=路径")
    p.add_argument("--adapter", action="append", help="执行方使用的 adapter：名称=adapter（如 deepseek=opencode）")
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
    run_dir = mailbox.run_path(data_dir, args.run)
    meta = mailbox.load_meta(run_dir)
    if not meta["rounds"]:
        raise BridgeError("no_rounds", "这个 run 还没有轮次")
    n = args.round or meta["rounds"][-1]["n"]
    rdir = mailbox.round_dir(run_dir, n)
    if args.json:
        reply_path = os.path.join(rdir, "reply.json")
        reply = None
        if os.path.exists(reply_path):
            with open(reply_path, encoding="utf-8") as fh:
                reply = json.load(fh)
        emit({"event": "show", "meta": meta, "round": n, "reply": reply})
        return EXIT_OK
    md = os.path.join(rdir, "reply.md")
    if os.path.exists(md):
        with open(md, encoding="utf-8") as fh:
            sys.stdout.write(fh.read())
        return EXIT_OK
    rnd = next((r for r in meta["rounds"] if r["n"] == n), {})
    emit({"event": "show", "run_id": meta["run_id"], "round": n, "status": rnd.get("status"),
          "error": rnd.get("error"), "evidence": rdir})
    return EXIT_OK if rnd.get("status") in mailbox.ACTIVE_STATES else EXIT_FAILED


def _find(data_dir, args):
    """当前对话绑定的 run。同一 (执行方, 任务) 优先用新格式键（host:会话#执行方#任务），
    旧键（host:会话，0.1.0）只在对应新键缺失时补位。顶层 run_id 只指向唯一一个可续接（归属当前主窗口）的 run。"""
    host = resolve_host(args.host)
    key = host_key(host, args.host_session)
    if not key:
        emit({"event": "find", "host": host, "host_session": None, "runs": [], "run_id": None,
              "hint": "没有可用的会话 ID：请用 list --project <项目目录> 或对话里记下的 run_id，确定不了就问用户"})
        return EXIT_OK
    bindings = SessionStore(data_dir).snapshot()["bindings"]
    bound = binding_hosts(bindings)
    new, legacy = {}, []
    for bkey, value in bindings.items():
        if bkey.startswith(key + "#"):
            _, worker, task = bkey.rsplit("#", 2)
            new[(worker, task)] = value["run_id"]
        elif bkey == key:
            legacy.append(value["run_id"])
    found = []
    for run_id in legacy + list(new.values()):
        try:  # 执行方、任务类型和归属以 run 自己的记录为准
            m = mailbox.load_meta(mailbox.run_path(data_dir, run_id))
        except BridgeError:
            m = None
        worker, task = (m.get("worker"), m.get("task", "review")) if m else (None, None)
        if run_id in legacy and new.get((worker, task)) not in (None, run_id):
            continue   # 新键已经覆盖这个 (执行方, 任务)，旧键不再补位
        if any(f["run_id"] == run_id for f in found):
            continue
        owner = run_owner(m, bound.get(run_id, ())) if m else {"host": None, "conflict": False}
        item = {"worker": worker, "task": task, "run_id": run_id, "host": owner["host"],
                "resumable": bool(m) and not owner["conflict"] and owner["host"] == host}
        if owner.get("conflict"):
            item["owner_conflict"] = owner["evidence"]
        found.append(item)
    resumable = [f for f in found if f["resumable"]]
    emit({"event": "find", "host": host, "host_session": key, "runs": found,
          "run_id": resumable[0]["run_id"] if len(resumable) == 1 else None})
    return EXIT_OK


def _doctor(cfg, data_dir):
    problems = []
    for name, wcfg in (cfg.get("workers") or {}).items():
        try:
            problems += [f"{name}: {p}" for p in get_adapter(wcfg).check()]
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
    emit({"event": "doctor", "ok": not problems, "problems": problems, "config_path": cfg["_path"],
          "data_dir": data_dir, "cli": os.path.realpath(sys.argv[0]) if sys.argv and sys.argv[0] else None,
          "version": __version__, "main_agents": cfg.get("main_agents"),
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
            bound = binding_hosts(SessionStore(data_dir).snapshot()["bindings"])
            runs = [mailbox.summarize(m, run_owner(m, bound.get(m.get("run_id"), ())))
                    for m in mailbox.iter_metas(data_dir)
                    if not project or m.get("project_dir") == project]
            emit({"event": "list", "data_dir": data_dir, "runs": runs[: args.limit]})
            return EXIT_OK
        if args.cmd == "find":
            return _find(data_dir, args)
        if args.cmd == "clean":
            core.clean(data_dir, older_than_days=_days(args.older_than), run_id=args.run, dry_run=args.dry_run)
            return EXIT_OK
        if args.cmd == "doctor":
            return _doctor(cfg, data_dir)
    except BridgeError as exc:
        emit(exc.to_event())
        return exc.exit_code
    except KeyboardInterrupt:
        emit({"event": "error", "code": "interrupted", "message": "被中断"})
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
