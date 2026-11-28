"""执行方进程运行器：所有 adapter 共用的进程管理。

adapter 只负责“怎么调用这个 agent”（命令、环境、事件含义、收尾）；运行器负责：
- 用新进程组启动执行方，cwd = 项目目录；启动后立刻通过 req.on_spawn 报告进程组信息（供清理记录补写）；
- 一次性把请求写进 stdin 后关闭；
- 并发读 stdout / stderr，按原始字节落盘，有字节上限；stdout 逐行解析 JSON，交给 adapter；
- 统一比较会话 ID：首个确认的 ID（续接时是预期 ID）之外再出现别的 ID → 记冲突并立即停止；
  首次确认时调用 on_session_id（执行方还在运行时就回调，尽早落盘）；
- 超时、冲突、输出超限、中断时停止整个进程组，并确认进程组真的退出了（终止状态见 verify_group）。

线程分工（单一写入者）：
- 读线程只把解析好的事件放进有界队列，自己不碰记录；
- 主线程（调用 run_stream 的线程）是唯一调用 on_event / on_session_id 的地方，也就是唯一写 meta 的地方；
- 看门狗线程只管停止：超时、停止请求一到就执行 TERM → 等待 → KILL → 复核，期限不受主线程落盘拖慢。
正常结束必须读到 stdout 和 stderr 的 EOF（或读失败）再冻结结果；停止之后已消费的事件冻结，后面的只排空不处理。

事件处理函数 on_event(event, run)：event 一定是 JSON 对象（dict）。不是 JSON 的行、合法 JSON 但不是对象的帧
都不交给 adapter；后者记一条诊断。返回 False 表示不再处理后续事件。
函数里抛出的异常按“读取执行方输出失败”处理（同时停止执行方）。
run.session(sid, kind) 报告 adapter 认可的会话 ID，返回 False 表示冲突（运行器已请求停止）。
"""

import json
import os
import queue
import signal
import subprocess
import threading
import time

# 输出上限。校准（2026-11）：实测最长的 Codex 高强度审核 stdout 约 317 KB、单行约 54 KB，stderr 为 0；
# 上限留约 25 倍余量。测试可以通过 RoundRequest.limits 改小。
DEFAULT_LIMITS = {"stdout": 8 << 20, "stderr": 8 << 20, "frame": 2 << 20}
CHUNK = 64 << 10
QUEUE_MAX = 1024
TERM_GRACE = 10        # 正常停止：TERM 之后等多久再 KILL
QUICK_GRACE = 2        # 读取出错、残留子进程：更短的宽限
KILL_WAIT = 5          # KILL 之后等进程组消失
READER_JOIN = 10       # 进程组没了以后，等读线程读到 EOF 的上限
# 停止原因的优先级（只比较取消前已观察到的）：数字小的优先
STOP_PRIORITY = {"session_mismatch": 0, "output_limit_exceeded": 1, "timeout": 2, "reader_failed": 3,
                 "signal": 4, "completed": 9}
CLEAN_STATES = ("gone", "zombies_only")


class StreamRun:
    """一次运行的状态。adapter 在 on_event 里通过 session() 报告会话 ID、往 diag 里追加诊断。"""

    def __init__(self, req):
        self.req = req
        self.proc = None
        self.sid = None
        self.conflict = None
        self.error = None
        self.diag = []
        self.output_limit = None       # {"stream", "limit", "bytes", "truncated"}
        self.stop_reasons = []
        self.cleanup = None            # {"state", "pgid", ...}
        self.frozen = False            # 停止后：不再处理事件
        self.quick = False             # 停止时用短宽限（读取出错）
        self.pipe_held = False         # 进程组没了，管道却还被占着
        self._eof_deadline = None
        self._stop_request = threading.Event()
        self._wake = threading.Event()   # 叫醒看门狗：停止请求或本轮结束
        self._lock = threading.Lock()

    def result(self, completed, **extra):
        """adapter 收尾时用：把运行器掌握的公共字段填进 RoundResult。"""
        from .base import RoundResult
        return RoundResult(
            exit_code=self.exit_code,
            timed_out=self.reported_timeout,
            native_session_id=self.sid,
            completed=completed and not self.error,
            diagnostics=self.diag,
            error=self.error,
            session_conflict=self.conflict,
            output_limit=self.output_limit,
            stop_reason=self.stop_reason,
            cleanup=self.cleanup,
            **extra,
        )

    # ---- adapter 用 ----
    def session(self, sid, kind):
        first = self.sid or self.req.native_session_id
        if first and sid != first:
            # 续接到了别的会话，或同一轮里出现第二个会话 ID：立即停止，不等超时
            self.conflict = {"first": first, "got": sid, "event": kind}
            self.request_stop("session_mismatch")
            return False
        if not self.sid:
            self.sid = sid
            self.req.on_session_id(sid)
        return True

    def note_non_object(self, event):
        """合法 JSON 但不是对象的帧：忽略。诊断里只记一条，后面的只计数，避免刷屏。"""
        for d in self.diag:
            if d.get("type") == "non_object_frame":
                d["count"] += 1
                return
        self.diag.append({"type": "non_object_frame", "count": 1, "sample": json.dumps(event)[:100],
                          "message": "执行方输出了不是 JSON 对象的帧，已忽略"})

    # ---- 运行器内部 ----
    def request_stop(self, reason, quick=False):
        with self._lock:
            if reason not in self.stop_reasons:
                self.stop_reasons.append(reason)
            if quick:
                self.quick = True
        self._stop_request.set()
        self._wake.set()

    @property
    def stop_reason(self):
        reasons = self.stop_reasons or ["completed"]
        return min(reasons, key=lambda r: STOP_PRIORITY.get(r, 5))

    @property
    def exit_code(self):
        return self.proc.returncode if self.proc else None

    @property
    def reported_timeout(self):
        """超时只在没有更高优先级原因（冲突、输出超限）时才算主结果。"""
        return self.stop_reason == "timeout"

    @property
    def cleanup_ok(self):
        return bool(self.cleanup) and self.cleanup.get("state") in CLEAN_STATES


def run_stream(req, cmd, env, on_event):
    """启动执行方并跑完一轮，返回 StreamRun。父进程被中断时，停止执行方、记好终止状态后原样抛出
    （终止状态同时写进 req.observed，供调用方在中断路径里记录）。"""
    run = StreamRun(req)
    guard = getattr(req, "guard", None)
    if guard is not None:   # 写入保护：命令外面套一层（如 sandbox-exec），TMPDIR 等指向本轮私有 tmp
        cmd = guard.wrap(cmd)
        env = guard.env(env)
    limits = dict(DEFAULT_LIMITS, **(getattr(req, "limits", None) or {}))
    events = queue.Queue(maxsize=QUEUE_MAX)
    done = {"stdout": threading.Event(), "stderr": threading.Event()}
    stopped = threading.Event()        # 看门狗执行完停止流程
    finished = threading.Event()       # 主线程不再需要看门狗
    deadline = time.monotonic() + req.timeout_s
    # 管道和证据日志的关闭责任（单一关闭者）：
    # - 主线程收尾时，已读完（或读线程没启动）的流由主线程关管道；
    # - 还在阻塞读的流不能抢关描述符，主线程只把 handed_off 标上，读线程退出时自己关管道；
    # - 证据日志一律由主线程在返回前关闭，同时标上 sealed（本轮结果在返回时冻结）。
    # 读线程的一切“发布”——写证据日志、记输出超限、记读取错误 / 诊断、请求停止——都在 io_lock 下
    # 先看 sealed 再做；sealed 之后迟到的读线程只排空管道，不再改动日志和结果。
    # io_lock 里只做写文件、改字段、关描述符，不做 os.read，也不碰事件队列。
    # done[stream] 与 handed_off[stream] 也都在 io_lock 下读写，保证每条管道恰好被关一次。
    io_lock = threading.Lock()
    sealed = threading.Event()
    handed_off = {"stdout": False, "stderr": False}

    out = open(req.stdout_path, "wb")
    err = open(req.stderr_path, "wb")
    try:
        pre_spawn = getattr(req, "pre_spawn", None)
        if pre_spawn:
            pre_spawn()   # 例如写入任务最后复核可写目录：抛异常 → 不启动
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=req.project_dir, env=env, start_new_session=True,
            close_fds=True,   # 系统沙箱管不到已经打开的描述符：除了三个管道，什么都不传给执行方
        )
    except BaseException:
        out.close()
        err.close()
        raise
    run.proc = proc
    pgid = proc.pid
    observed = getattr(req, "observed", None)

    def over_limit(stream, limit_name, nbytes, truncated):
        """记输出超限并请求停止。调用方必须持有 io_lock 并已确认没有 sealed（见 frame_limit / keep_within）。"""
        if run.output_limit is None:
            run.output_limit = {"stream": stream, "limit": limit_name, "limit_bytes": limits[limit_name],
                                "bytes": nbytes, "truncated": truncated}
        run.request_stop("output_limit_exceeded")

    def frame_limit(nbytes):
        with io_lock:
            if not sealed.is_set():
                over_limit("stdout", "frame", nbytes, True)

    def keep_within(stream, fh, total, chunk):
        """把这一块里限额以内的部分写进证据日志；超出限额（含“恰好写满之后再来的字节”）就报超限。
        返回这一块里能交给解析器的部分（超限后为空）。
        已 sealed（run_stream 收尾已关闭证据日志）时：只排空，不写日志、不再改动本轮结果。"""
        with io_lock:
            if sealed.is_set():
                return b""
            room = limits[stream] - total
            if len(chunk) <= room:
                fh.write(chunk)
                fh.flush()
                return chunk
            if room > 0:
                fh.write(chunk[:room])
                fh.flush()
            over_limit(stream, stream, total + len(chunk), True)
            return b""

    def reader_done(stream, pipe):
        """读线程退出：标记读完；主线程已把这条管道交给读线程（它返回时这条流还在读）就由读线程关闭。"""
        with io_lock:
            done[stream].set()
            orphaned = handed_off[stream]
        if orphaned:
            _close_quietly(pipe)

    def read_stdout():
        total, partial = 0, b""
        try:
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, CHUNK)
                if not chunk:
                    break
                usable = keep_within("stdout", out, total, chunk)
                total += len(chunk)
                if run.output_limit:
                    continue                      # 超限后只排空管道，不再解析
                partial += usable
                while b"\n" in partial:
                    line, partial = partial.split(b"\n", 1)
                    if len(line) > limits["frame"]:   # 完整的一行也要先按字节检查，再交给解析器
                        frame_limit(len(line))
                        break
                    _deliver(line)
                if run.output_limit:
                    continue
                if len(partial) > limits["frame"]:    # 还没读到换行的超长帧
                    frame_limit(len(partial))
                    partial = b""
            if partial and not run.output_limit:
                if len(partial) > limits["frame"]:
                    frame_limit(len(partial))
                else:
                    _deliver(partial)
        except Exception as exc:
            with io_lock:
                if not sealed.is_set():
                    run.error = run.error or f"读取执行方输出失败：{exc}"
                    run.request_stop("reader_failed", quick=True)
        finally:
            reader_done("stdout", proc.stdout)

    def _deliver(line):
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            return
        while not run.frozen:
            try:
                events.put(event, timeout=0.2)
                return
            except queue.Full:
                continue

    def read_stderr():
        total = 0
        try:
            fd = proc.stderr.fileno()
            while True:
                chunk = os.read(fd, CHUNK)
                if not chunk:
                    break
                if not run.output_limit or run.output_limit.get("stream") != "stderr":
                    keep_within("stderr", err, total, chunk)
                total += len(chunk)
        except Exception as exc:
            with io_lock:
                if not sealed.is_set():
                    run.diag.append({"type": "stderr", "message": f"读取执行方 stderr 失败：{exc}"})
        finally:
            reader_done("stderr", proc.stderr)

    def feed():
        try:
            proc.stdin.write(req.prompt.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            run.diag.append({"type": "stdin", "message": "执行方提前关闭了输入"})

    def watchdog():
        """超时或收到停止请求时停止进程组。期限只看墙钟，不等主线程。"""
        while not finished.is_set() and not run._stop_request.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                run.request_stop("timeout")
                break
            run._wake.wait(timeout=remaining)
        if run._stop_request.is_set():
            run.cleanup = stop_group(proc, grace=QUICK_GRACE if run.quick else TERM_GRACE)
        stopped.set()

    threads = [threading.Thread(target=f, daemon=True) for f in (read_stdout, read_stderr, feed)]
    dog = threading.Thread(target=watchdog, daemon=True)
    started = []                      # 真正启动了的线程：收尾只等它们（中断可能发生在启动之前）
    interrupted = None
    try:
        _notify_spawn(req, run, proc)
        for t in threads:
            t.start()
            started.append(t)
        dog.start()
        started.append(dog)
        _consume(run, proc, events, done, on_event)
    except BaseException as exc:      # 父进程被中断（Ctrl+C / SIGTERM）：先停执行方，再原样抛出
        interrupted = exc
        run.request_stop("signal")
    finally:
        run.frozen = True
        # 没启动的读线程永远不会报 EOF：它那条管道没人读，谈不上“被占着”，直接当作已读完。
        # 按每条流分别处理——中断可能落在 stdout 读线程已启动、stderr 还没启动的时候。
        for stream, t in (("stdout", threads[0]), ("stderr", threads[1])):
            if t not in started:
                done[stream].set()
        try:
            _finish(run, proc, pgid, done, stopped, finished, dog, dog in started)
        except BaseException as exc:   # 收尾时又被中断：终止状态记成无法确认，不丢
            interrupted = interrupted or exc
            if not run.cleanup_ok:
                run.cleanup = {"state": "unverified", "pgid": pgid, "detail": "interrupted_during_cleanup"}
        for t in started:
            if t is not dog:
                _join(t, 0.5)
        with io_lock:
            for stream, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
                if done[stream].is_set():
                    _close_quietly(pipe)      # 读完了，或读线程没启动（上面已标成读完）
                else:
                    # 仍被阻塞读取持有的管道不抢关（关了会让读线程出错、描述符还可能被复用）：
                    # 交给读线程，它读到 EOF 或出错退出时自己关（见 reader_done）
                    handed_off[stream] = True
            # 证据日志在返回前关闭并封存结果；迟到的读线程在 io_lock 下看到 sealed，就不再写日志、不再改结果
            sealed.set()
            for fh in (out, err):
                _close_quietly(fh)
        _close_quietly(proc.stdin)
        if observed is not None:
            observed.update(cleanup=run.cleanup, stop_reason=run.stop_reason)
    if interrupted is not None:
        raise interrupted
    return run


def _close_quietly(fh):
    if fh is None:
        return
    try:
        fh.close()
    except OSError:
        pass


def _notify_spawn(req, run, proc):
    on_spawn = getattr(req, "on_spawn", None)
    if not on_spawn:
        return
    try:
        on_spawn({"pgid": proc.pid, "leader_pid": proc.pid, "leader_started": process_started(proc.pid)})
    except Exception as exc:   # 记不下进程信息：照样跑完，由调用方按存储错误处理
        run.diag.append({"type": "bridge", "message": f"记录执行方进程信息失败：{exc}"})


def _consume(run, proc, events, done, on_event):
    """主线程：处理事件，直到执行方退出且两条流都读到 EOF，或收到停止请求。"""
    handling = True
    while True:
        if run._stop_request.is_set():
            return
        try:
            event = events.get(timeout=0.1)
        except queue.Empty:
            if run._stop_request.is_set():
                return
            if done["stdout"].is_set() and done["stderr"].is_set() and events.empty():
                return
            if proc.poll() is not None and not (done["stdout"].is_set() and done["stderr"].is_set()):
                # 启动器已退出、管道还没 EOF：进程组里还有残留子进程，或管道被组外进程占着
                if _wait_streams(run, proc, done, events):
                    continue
                return
            continue
        if not handling or run._stop_request.is_set():
            continue
        if not isinstance(event, dict):
            run.note_non_object(event)
            continue
        try:
            if on_event(event, run) is False:
                handling = False
        except Exception as exc:
            run.error = run.error or f"读取执行方输出失败：{exc}"
            run.request_stop("reader_failed", quick=True)
            return


def _wait_streams(run, proc, done, events):
    """启动器退出后：残留子进程先按短宽限停掉，再给读线程一段有界时间读到 EOF。返回 True 表示可以继续消费。"""
    if run._eof_deadline is None:
        if group_state(proc.pid) not in CLEAN_STATES and not run._stop_request.is_set():
            run.cleanup = stop_group(proc, grace=QUICK_GRACE)
        run._eof_deadline = time.monotonic() + READER_JOIN   # 只给一次有界窗口，不因新事件重置
    end = run._eof_deadline
    while time.monotonic() < end:
        if done["stdout"].is_set() and done["stderr"].is_set():
            return True
        if not events.empty() or run._stop_request.is_set():
            return True
        time.sleep(0.05)
    return False      # 管道还没 EOF：_finish 里确认进程组状态后再判定是不是被占着


def _finish(run, proc, pgid, done, stopped, finished, dog, dog_started=True):
    """收尾：确认进程组的终止状态。停止期间再次收到中断也不放弃清理（有界）。
    看门狗还没启动（例如在 on_spawn 回调里就被中断）时不等它，下面直接停进程组。"""
    if run._stop_request.is_set() and dog_started:
        _wait_event(stopped, TERM_GRACE + KILL_WAIT + 10)
    finished.set()
    run._wake.set()
    if dog_started:
        _join(dog, 2)
    if not run.cleanup_ok:
        state = group_state(pgid) if proc.poll() is not None else "alive"
        if state in CLEAN_STATES:
            run.cleanup = dict(run.cleanup or {}, state=state, pgid=pgid)
        else:
            # 正常结束但组里还有残留子进程、启动器还没退出，或看门狗没能停干净：再停一次（有界）
            again = stop_group(proc, grace=QUICK_GRACE)
            again["signals"] = (run.cleanup or {}).get("signals", []) + again["signals"]
            run.cleanup = again
    # 没启动的读线程在调用前已标成读完（见 run_stream），这里只看真正在读的流
    if run.cleanup_ok and not (done["stdout"].is_set() and done["stderr"].is_set()):
        # 进程组没了，管道却还没 EOF：给读线程一小段时间（正常路径里已经等过 READER_JOIN 的不再久等）
        wait = 1.0 if run._eof_deadline is not None else READER_JOIN
        end = time.monotonic() + wait
        while time.monotonic() < end and not (done["stdout"].is_set() and done["stderr"].is_set()):
            time.sleep(0.05)
        if not (done["stdout"].is_set() and done["stderr"].is_set()):
            # 有进程逃出了进程组、还占着管道，可能还在运行
            run.pipe_held = True
            if not run.error:
                run.error = "执行方输出没有读完（管道仍被占用）"
            run.cleanup = dict(run.cleanup, state="unverified", detail="pipe_held")
    run.cleanup.setdefault("pgid", pgid)


def _wait_event(event, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if event.wait(timeout=max(0.0, end - time.monotonic())):
                return True
        except BaseException:      # 清理途中再次收到中断：继续等（有界）
            continue
    return event.is_set()


def _join(thread, seconds):
    end = time.monotonic() + seconds
    while thread.is_alive() and time.monotonic() < end:
        try:
            thread.join(timeout=max(0.0, end - time.monotonic()))
        except BaseException:
            continue


# ---------------------------------------------------------------- 进程组

def process_started(pid):
    """进程的启动时间（ps 的 lstart 文本），只用于诊断和防 PID 复用的记录。读不到返回 None。"""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    return text or None


def group_members(pgid):
    """进程组成员 [(pid, stat)]。查询失败返回 None（不是空列表：查不到 ≠ 组已空）。"""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    found = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == str(pgid) and parts[0].isdigit():
            found.append((int(parts[0]), parts[2]))
    return found


def group_state(pgid):
    """只查询、不发信号（可用于复核历史进程组）：
    gone = 组已不存在；zombies_only = 只剩僵尸；alive = 还有活进程；unverified = 无法确认。"""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        pass                      # 可能只剩僵尸，或有别的用户的进程：靠 ps 判断
    except OSError:
        return "unverified"
    members = group_members(pgid)
    if members is None:
        return "unverified"
    if not members:
        # killpg 说组还在，ps 却看不到：可能是刚退出的瞬间，再查一次
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return "gone"
        except OSError:
            return "unverified"
        return "unverified"
    if all(stat.startswith("Z") for _, stat in members):
        return "zombies_only"
    return "alive"


def signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        for pid, stat in group_members(pgid) or []:
            if stat.startswith("Z"):
                continue
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass


def stop_group(proc, grace=TERM_GRACE):
    """停止整个进程组：SIGTERM → 宽限期 → SIGKILL → 复核。返回终止状态 {"state", "pgid", "signals"}。
    启动器本身也会被回收（proc.wait），不留僵尸。"""
    pgid = proc.pid
    sent = []

    def settled():
        if proc.poll() is None:
            return None
        state = group_state(pgid)
        return state if state in CLEAN_STATES else None

    state = settled()
    if state is None:
        signal_group(pgid, signal.SIGTERM)
        sent.append("TERM")
        end = time.monotonic() + grace
        while time.monotonic() < end:
            state = settled()
            if state:
                break
            time.sleep(0.1)
    if state is None:
        signal_group(pgid, signal.SIGKILL)
        sent.append("KILL")
        end = time.monotonic() + KILL_WAIT
        while time.monotonic() < end:
            state = settled()
            if state:
                break
            time.sleep(0.1)
    if state is None:
        state = group_state(pgid) if proc.poll() is not None else "alive"
    return {"state": state, "pgid": pgid, "signals": sent}
