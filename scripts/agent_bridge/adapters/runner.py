"""执行方进程运行器：所有 adapter 共用的进程管理。

adapter 只负责“怎么调用这个 agent”（命令、环境、事件含义、收尾）；运行器负责：
- 用新进程组启动执行方，cwd = 项目目录；
- 一次性把请求写进 stdin 后关闭；
- 逐行读 stdout、原样落盘、解析 JSON，交给 adapter 的事件处理函数；
- 统一比较会话 ID：首个确认的 ID（续接时是预期 ID）之外再出现别的 ID → 记冲突并立即停止；
  首次确认时调用 on_session_id（执行方还在运行时就回调，尽早落盘）；
- 超时、中断（BaseException）时停止整个进程组，收尾时清理残留子进程、关管道。

事件处理函数 on_event(event, ctx)：event 一定是 JSON 对象（dict）。不是 JSON 的行、合法 JSON 但不是对象的帧
（数组、数字、字符串）都不交给 adapter；后者记一条诊断。stdout 按原始字节落盘（不做有损解码）。
返回 False 表示停止读取。函数里抛出的异常按“读取执行方输出失败”处理（同时停止执行方）。
ctx.session(sid, kind) 报告 adapter 认可的会话 ID，返回 False 表示冲突（运行器已停止执行方）。
"""

import json
import os
import signal
import subprocess
import threading
import time


class StreamRun:
    """一次运行的状态。adapter 在 on_event 里通过 session() 报告会话 ID、往 diag 里追加诊断。"""

    def __init__(self, req):
        self.req = req
        self.proc = None
        self.sid = None
        self.conflict = None
        self.mismatch = False
        self.error = None
        self.diag = []
        self.timed_out = False

    def note_non_object(self, event):
        """合法 JSON 但不是对象的帧：忽略。诊断里只记一条，后面的只计数，避免刷屏。"""
        for d in self.diag:
            if d.get("type") == "non_object_frame":
                d["count"] += 1
                return
        self.diag.append({"type": "non_object_frame", "count": 1, "sample": json.dumps(event)[:100],
                          "message": "执行方输出了不是 JSON 对象的帧，已忽略"})

    def session(self, sid, kind):
        first = self.sid or self.req.native_session_id
        if first and sid != first:
            # 续接到了别的会话，或同一轮里出现第二个会话 ID：立即停止，不等超时
            self.mismatch = True
            self.conflict = {"first": first, "got": sid, "event": kind}
            stop(self.proc)
            return False
        if not self.sid:
            self.sid = sid
            self.req.on_session_id(sid)
        return True

    @property
    def exit_code(self):
        return self.proc.returncode if self.proc else None

    @property
    def reported_timeout(self):
        return self.timed_out and not self.mismatch


def run_stream(req, cmd, env, on_event):
    """启动执行方并跑完一轮，返回 StreamRun。父进程被中断时停止执行方后原样抛出。"""
    run = StreamRun(req)
    deadline = time.monotonic() + req.timeout_s
    with open(req.stdout_path, "wb") as out, \
            open(req.stderr_path, "w", encoding="utf-8") as err:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            cwd=req.project_dir, env=env, start_new_session=True,
        )
        run.proc = proc

        def pump():
            try:
                for raw in proc.stdout:
                    out.write(raw)   # 原样落盘：证据里保留执行方真实输出的字节
                    out.flush()
                    try:
                        event = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        run.note_non_object(event)
                        continue
                    if on_event(event, run) is False:
                        return
            except Exception as exc:  # 交给主线程统一处理，不静默
                run.error = f"读取执行方输出失败：{exc}"
                stop(proc, grace=2)

        def feed():
            try:
                proc.stdin.write(req.prompt.encode("utf-8"))
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                run.diag.append({"type": "stdin", "message": "执行方提前关闭了输入"})

        reader = threading.Thread(target=pump, daemon=True)
        writer = threading.Thread(target=feed, daemon=True)
        reader.start()
        writer.start()
        try:
            # 同一个截止时间覆盖“写入请求”和“等待退出”
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            run.timed_out = True
            stop(proc)
        except BaseException:
            stop(proc)  # 父进程被中断：回收执行方进程组
            raise
        if group_alive(proc.pid):
            stop(proc, grace=2)  # 启动器已退出，但进程组里还有残留子进程
        reader.join(timeout=10)
        writer.join(timeout=1)
        if reader.is_alive() and not run.error:
            run.error = "执行方输出没有读完（管道仍被占用）"
        for pipe in (proc.stdout, proc.stdin):
            try:
                pipe.close()
            except OSError:
                pass
    return run


# ---------------------------------------------------------------- 进程组

def members(pgid):
    """进程组里还活着的进程（killpg 遇到僵尸进程会报 EPERM，这时逐个处理）。"""
    try:
        out = subprocess.run(["pgrep", "-g", str(pgid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [int(x) for x in out.split() if x.isdigit()]


def signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        for pid in members(pgid):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return bool(members(pgid))


def stop(proc, grace=10):
    """停止整个进程组：先 SIGTERM，宽限期后对仍存活的组成员 SIGKILL。"""
    pgid = proc.pid
    signal_group(pgid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end:
        if proc.poll() is not None and not group_alive(pgid):
            return
        time.sleep(0.2)
    signal_group(pgid, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
