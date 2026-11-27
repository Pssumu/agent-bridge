"""信箱：run 目录、meta.json、信件。

<data>/runs/<run_id>/
  meta.json
  inputs/<NN-name>/
  rounds/<NN>/request.md prompt.md stdout.jsonl stderr.log reply.json reply.md
"""

import os
import re
import secrets

from .errors import BridgeError, StorageError, storage_error
from .fsutil import atomic_write_json, atomic_write_text, makedirs, now, now_iso, read_json

RUN_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[\w-]{1,40}-[0-9a-f]{6}$")
ACTIVE_STATES = ("preparing", "accepted", "running")


def slugify(text, limit=40):
    text = re.sub(r"[^\w]+", "-", text or "", flags=re.UNICODE).strip("-_")
    return (text[:limit].strip("-_") or "task").lower()


def runs_root(data_dir):
    return os.path.join(data_dir, "runs")


def run_path(data_dir, run_id):
    if not RUN_ID_RE.match(run_id or ""):
        raise BridgeError("bad_run_id", f"run_id 格式不对：{run_id}")
    path = os.path.join(runs_root(data_dir), run_id)
    if not os.path.isfile(os.path.join(path, "meta.json")):
        raise BridgeError("run_not_found", f"找不到 run：{run_id}", data_dir=data_dir)
    return path


def create_run(data_dir, title, meta):
    makedirs(runs_root(data_dir))
    run_id = f"{now().strftime('%Y%m%d-%H%M%S')}-{slugify(title)}-{secrets.token_hex(3)}"
    path = os.path.join(runs_root(data_dir), run_id)
    try:
        os.makedirs(path)  # 随机后缀保证不重名；已存在会抛错
    except OSError as exc:
        raise storage_error(exc, path, "create_run") from None
    meta = dict(meta, run_id=run_id, created=now_iso(), updated=now_iso())
    save_meta(path, meta)
    return run_id, path, meta


def load_meta(run_dir):
    meta = read_json(os.path.join(run_dir, "meta.json"))
    if meta is None:
        raise BridgeError("run_not_found", f"找不到 meta.json：{run_dir}")
    if not isinstance(meta, dict) or not isinstance(meta.get("rounds", []), list):
        raise StorageError("data_corrupt", f"meta.json 结构不对：{run_dir}", path=run_dir, operation="read")
    return meta


def save_meta(run_dir, meta):
    meta["updated"] = now_iso()
    atomic_write_json(os.path.join(run_dir, "meta.json"), meta)


def round_dir(run_dir, n):
    return os.path.join(run_dir, "rounds", f"{n:02d}")


def run_lock(run_dir):
    return os.path.join(run_dir, ".lock")


def write_letter(path, sender, recipient, body, re_=None, extra=None):
    """写 agent-hub 格式的信：frontmatter + 正文。"""
    lines = ["---", f"from: {sender}", f"to: {recipient}", f"date: {now().isoformat(timespec='minutes')}"]
    if re_:
        lines.append(f"re: {re_}")
    for key, value in (extra or {}).items():
        lines.append(f"{key}: {value}")
    lines += ["---", "", body.rstrip(), ""]
    atomic_write_text(path, "\n".join(lines))


def iter_metas(data_dir, errors=None):
    """所有 run 的 meta。读不了或损坏的跳过；传入 errors 列表时把它们记进去（list 会显示）。"""
    root = runs_root(data_dir)
    if not os.path.isdir(root):
        return []
    metas = []
    try:
        names = os.listdir(root)
    except OSError as exc:
        raise storage_error(exc, root, "list") from None
    for name in names:
        try:
            meta = read_json(os.path.join(root, name, "meta.json"))
        except BridgeError as exc:
            if errors is not None:
                errors.append({"run_id": name, "code": exc.code, "message": exc.message})
            continue
        if meta is None:
            continue
        if not isinstance(meta, dict) or not isinstance(meta.get("rounds", []), list):
            if errors is not None:
                errors.append({"run_id": name, "code": "data_corrupt", "message": "meta.json 结构不对"})
            continue
        metas.append(meta)
    metas.sort(key=lambda m: m.get("created", ""), reverse=True)
    return metas


def summarize(meta, owner=None):
    """owner 是 hosts.run_owner 的结果；不传则只显示记录里的 host。"""
    rounds = meta.get("rounds") or []
    out = {
        "run_id": meta.get("run_id"),
        "title": meta.get("title"),
        "host": owner["host"] if owner else meta.get("host"),
        "worker": meta.get("worker"),
        "task": meta.get("task", "review"),
        "project_dir": meta.get("project_dir"),
        "status": meta.get("status"),
        "rounds": len(rounds),
        "created": meta.get("created"),
        "updated": meta.get("updated"),
        "host_session": meta.get("host_session"),
    }
    pending = [r["cleanup_pending"].get("id") for r in rounds if r.get("cleanup_pending")]
    if pending:
        out["cleanup_pending"] = pending   # 执行方进程没能确认已退出：续接前要先处理
    if owner and owner.get("conflict"):
        out["owner_conflict"] = owner["evidence"]
    return out
