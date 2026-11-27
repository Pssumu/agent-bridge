"""主窗口会话 ↔ run 的绑定。sessions.json 的每次读改写都持有全局锁。"""

import contextlib
import os

from .errors import BridgeError, StorageError
from .fsutil import atomic_write_json, file_lock, now_iso, read_json


def host_key(host, session_id):
    """无效或未替换的会话 ID（如字面量 ${CLAUDE_SESSION_ID}）视为没有。

    会话 ID 不能含 # 和空白：绑定键是 host:会话#执行方#任务，会话 ID 带 # 会和别的对话的键撞上
    （例如会话 abc#codex#review 和会话 abc 的 codex 审核）。真实的 Claude / Codex 会话 ID 都是 UUID 类字符串。"""
    sid = (session_id or "").strip()
    if not sid or "$" in sid or "{" in sid:
        return None
    if "#" in sid or any(c.isspace() or ord(c) < 32 for c in sid):
        raise BridgeError("bad_argument", f"会话 ID 不合法：{sid!r}（不能含 # 或空白）", host_session=sid)
    return f"{host}:{sid}"


def binding_key(key, worker, task="review"):
    """绑定按 主窗口会话 + 执行方 + 任务类型 区分：同一对话里可同时有“Codex 审核”和“DeepSeek 写代码”两个话题。"""
    return f"{key}#{worker}#{task}" if key else None


class SessionStore:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "sessions.json")
        self.lock_path = os.path.join(data_dir, "locks", "sessions.lock")

    @contextlib.contextmanager
    def locked(self):
        with file_lock(self.lock_path):
            data = self._load()
            yield data
            atomic_write_json(self.path, data)

    def read(self):
        with file_lock(self.lock_path):
            return self._load()

    def snapshot(self):
        """不加锁的只读快照：sessions.json 是原子发布的，读到的总是某个完整版本。
        用于 list / find 这类只读命令，归档目录只读时也能用。"""
        return self._load()

    def _load(self):
        data = read_json(self.path, {"version": 1, "bindings": {}})
        bindings = data.get("bindings") if isinstance(data, dict) else None
        if not isinstance(bindings, dict) or not all(isinstance(v, dict) for v in bindings.values()):
            raise StorageError("data_corrupt", f"sessions.json 结构不对（应为含 bindings 对象的 JSON 对象）：{self.path}",
                               path=self.path, operation="read")
        return data

    @staticmethod
    def bind(data, key, run_id, worker=None, task=None):
        """写绑定。key 是 host:会话#执行方#任务；值里同时记结构化字段（host、session、worker、task），
        查找时以字段为准、不再解析键——会话 ID 是不透明的，可能含 # 或 :。旧版程序只读 run_id，照样能用。"""
        if not key:
            return
        value = {"run_id": run_id, "bound": now_iso()}
        host, sid = split_host_key(key.rsplit("#", 2)[0] if worker else key)
        if host:
            value.update(host=host, session=sid)
        if worker:
            value.update(worker=worker, task=task or "review")
        data["bindings"][key] = value

    @staticmethod
    def unbind(data, key, run_id):
        if key and (data["bindings"].get(key) or {}).get("run_id") == run_id:
            del data["bindings"][key]


def split_host_key(key):
    """'codex:abc' → ('codex', 'abc')。主窗口名不含冒号（已校验），所以第一个冒号就是分隔。"""
    if not isinstance(key, str) or ":" not in key:
        return None, None
    host, sid = key.split(":", 1)
    return (host or None), (sid or None)


def bindings_for(bindings, key, tasks, verify=None, unverified=None):
    """当前对话（key = host:会话）的绑定，返回 (新格式 {(worker, task): run_id}, 旧格式 [run_id])。

    - 值里有结构化字段：按字段精确比较 host、session；
    - 只有键的新格式（0.2 / 0.3 写的）：键必须是 key + "#执行方#任务"，执行方名不含 #，任务是已知类型；
      这样会话 abc 不会匹配到会话 abc#def 的记录。反过来，0.1.0 里会话 abc#codex#review 的旧键
      和会话 abc 的 codex 审核键一模一样——传了 verify（run_id → 该 run 记录的 host_session）时，
      用 run 记录的 host_session 区分三种情况：等于当前对话 → 算；等于这条原始键 → 确认是 0.1.0 里
      另一个对话的，跳过；其他（run 被别的对话续接过、记录读不了）→ 确认不了，放进 unverified
      （如果传了列表），由调用方交给用户决定；
    - 0.1.0 旧键：键等于 key。
    """
    host, sid = split_host_key(key)
    new, legacy = {}, []
    for bkey, value in (bindings or {}).items():
        value = value or {}
        run_id = value.get("run_id")
        if not run_id:
            continue
        if value.get("session") is not None and value.get("worker"):
            if value.get("host") == host and value.get("session") == sid:
                new[(value["worker"], value.get("task", "review"))] = run_id
            continue
        if bkey == key:
            legacy.append(run_id)
            continue
        if not bkey.startswith(key + "#"):
            continue
        rest = bkey[len(key) + 1:].split("#")
        if len(rest) == 2 and rest[0] and rest[1] in tasks:
            if verify is not None:
                owner = verify(run_id)
                if owner == bkey:
                    continue
                if owner != key:
                    if unverified is not None:
                        unverified.append({"worker": rest[0], "task": rest[1], "run_id": run_id,
                                           "reason": "unreadable" if owner is None else "host_session_changed",
                                           "run_host_session": owner})
                    continue
            new[(rest[0], rest[1])] = run_id
    return new, legacy
