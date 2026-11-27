"""Codex CLI adapter（已在 codex-cli 0.172.0 上核对参数）。

要点（来自 codex-studio 两轮审核）：
- -s / -C 属于外层 exec，必须写在 resume 前面；每轮都显式写，不依赖继承。
- 请求经 stdin（参数 "-"）传入；schema、输出路径用绝对路径。
- stdout 是 JSONL 事件流：thread.started 带 thread_id；turn.completed 表示本轮结束。
"""

import json
import os
import signal
import subprocess
import threading
import time

from .base import Adapter, RoundRequest, RoundResult


class CodexAdapter(Adapter):
    name = "codex"
    tasks = ("review",)

    @property
    def bin(self):
        return self.cfg.get("bin")

    def check(self):
        problems = []
        if not self.bin or not os.access(self.bin, os.X_OK):
            problems.append(f"codex 不可执行：{self.bin}")
        node = self.node_bin()
        if self.cfg.get("path_prepend") and not node:
            problems.append("旧版配置里的 node 目录已失效，请重新 setup")
        if node and not os.access(node, os.X_OK):
            problems.append(f"codex 依赖的 node 不可执行：{node}（请重新 setup）")
        return problems

    def build_cmd(self, req: RoundRequest):
        cmd = [
            self.bin, "exec",
            "-s", "read-only",
            "-C", req.project_dir,
            "-c", 'approval_policy="never"',
            "-c", 'approvals_reviewer="user"',
            "--skip-git-repo-check",
        ]
        if req.model:
            cmd += ["-m", req.model]
        if req.effort:
            cmd += ["-c", f'model_reasoning_effort="{req.effort}"']
        tail = ["--json", "--output-schema", req.schema_path, "-o", req.reply_tmp]
        if req.native_session_id:
            cmd += ["resume", *tail, req.native_session_id, "-"]
        else:
            cmd += [*tail, "-"]
        return cmd

    def node_bin(self):
        node = self.cfg.get("node_bin")
        if not node:  # 兼容 0.1.0 早期配置：只存了 path_prepend 目录
            for d in self.cfg.get("path_prepend") or []:
                cand = os.path.join(d, "node")
                if os.access(cand, os.X_OK):
                    return cand
        return node

    def env(self):
        env = self.base_env()
        node = self.node_bin()
        extra = [os.path.dirname(node)] if node else []
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
        return env

    def run_round(self, req: RoundRequest) -> RoundResult:
        cmd = self.build_cmd(req)
        state = {"sid": None, "completed": False, "diag": [], "mismatch": False, "error": None,
                 "conflict": None}
        deadline = time.monotonic() + req.timeout_s
        with open(req.stdout_path, "w", encoding="utf-8") as out, \
                open(req.stderr_path, "w", encoding="utf-8") as err:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                cwd=req.project_dir, env=self.env(), start_new_session=True,
            )

            def pump():
                try:
                    _pump()
                except Exception as exc:  # 交给主线程统一处理，不静默
                    state["error"] = f"读取执行方输出失败：{exc}"
                    self._stop(proc, grace=2)

            def _pump():
                for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace")
                    out.write(line)
                    out.flush()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.get("type")
                    if kind == "thread.started" and event.get("thread_id"):
                        tid = event["thread_id"]
                        first = state["sid"] or req.native_session_id
                        if first and tid != first:
                            # 续接到了别的会话，或同一轮里出现第二个会话 ID：立即停止，不等超时
                            state["mismatch"] = True
                            state["conflict"] = {"first": first, "got": tid, "event": kind}
                            self._stop(proc)
                            return
                        if not state["sid"]:
                            state["sid"] = tid
                            req.on_session_id(tid)
                    elif kind == "turn.completed":
                        state["completed"] = True
                    elif kind in ("turn.failed", "error"):
                        state["diag"].append(event)

            def feed():
                try:
                    proc.stdin.write(req.prompt.encode("utf-8"))
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    state["diag"].append({"type": "stdin", "message": "执行方提前关闭了输入"})

            reader = threading.Thread(target=pump, daemon=True)
            writer = threading.Thread(target=feed, daemon=True)
            reader.start()
            writer.start()
            timed_out = False
            try:
                # 同一个截止时间覆盖“写入请求”和“等待退出”
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                self._stop(proc)
            except BaseException:
                self._stop(proc)  # 父进程被中断：回收执行方进程组
                raise
            if self._group_alive(proc.pid):
                self._stop(proc, grace=2)  # 启动器已退出，但进程组里还有残留子进程
            reader.join(timeout=10)
            writer.join(timeout=1)
            if reader.is_alive() and not state["error"]:
                state["error"] = "执行方输出没有读完（管道仍被占用）"
            for pipe in (proc.stdout, proc.stdin):
                try:
                    pipe.close()
                except OSError:
                    pass
        return RoundResult(
            exit_code=proc.returncode,
            timed_out=timed_out and not state["mismatch"],
            native_session_id=state["sid"],
            completed=state["completed"] and not state["error"],
            diagnostics=state["diag"],
            error=state["error"],
            session_conflict=state["conflict"],
        )

    @staticmethod
    def _members(pgid):
        """进程组里还活着的进程（killpg 遇到僵尸进程会报 EPERM，这时逐个处理）。"""
        try:
            out = subprocess.run(["pgrep", "-g", str(pgid)], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            return []
        return [int(x) for x in out.split() if x.isdigit()]

    @classmethod
    def _signal_group(cls, pgid, sig):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            for pid in cls._members(pgid):
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass

    @classmethod
    def _group_alive(cls, pgid):
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return bool(cls._members(pgid))

    @classmethod
    def _stop(cls, proc, grace=10):
        """停止整个进程组：先 SIGTERM，宽限期后对仍存活的组成员 SIGKILL。"""
        pgid = proc.pid
        cls._signal_group(pgid, signal.SIGTERM)
        end = time.monotonic() + grace
        while time.monotonic() < end:
            if proc.poll() is not None and not cls._group_alive(pgid):
                return
            time.sleep(0.2)
        cls._signal_group(pgid, signal.SIGKILL)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
