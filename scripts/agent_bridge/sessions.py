"""主窗口会话 ↔ run 的绑定。sessions.json 的每次读改写都持有全局锁。"""

import contextlib
import os

from .fsutil import atomic_write_json, file_lock, now_iso, read_json


def host_key(host, session_id):
    """无效或未替换的会话 ID（如字面量 ${CLAUDE_SESSION_ID}）视为没有。"""
    sid = (session_id or "").strip()
    if not sid or "$" in sid or "{" in sid:
        return None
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
            data = read_json(self.path, {"version": 1, "bindings": {}})
            yield data
            atomic_write_json(self.path, data)

    def read(self):
        with file_lock(self.lock_path):
            return read_json(self.path, {"version": 1, "bindings": {}})

    def snapshot(self):
        """不加锁的只读快照：sessions.json 是原子发布的，读到的总是某个完整版本。
        用于 list / find 这类只读命令，归档目录只读时也能用。"""
        return read_json(self.path, {"version": 1, "bindings": {}})

    @staticmethod
    def bind(data, key, run_id):
        if key:
            data["bindings"][key] = {"run_id": run_id, "bound": now_iso()}
