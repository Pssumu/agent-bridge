"""adapter 层的刻画测试：直接调用 adapter.run_round，锁住各执行方现有的事件处理行为。

- Characterize：用 fake_script.py 按脚本输出，逐条刻画会话 ID 来源、冲突、完成条件、畸形帧、版本门槛。
- Replay：回放 tests/fixtures/<adapter>/<版本>/ 里的真实 CLI 样本（首轮 + 续接）。
- Contract：每个登记的 adapter 都必须有假 CLI 和至少一份真实样本。

运行：python3 -m unittest tests.test_adapters -v
"""

import contextlib
import glob
import json
import os
import signal
import stat
import sys
import tempfile
import threading
import shutil
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge.adapters import REGISTRY                      # noqa: E402
from agent_bridge.adapters.base import RoundRequest             # noqa: E402
from agent_bridge.adapters.claude import ClaudeAdapter          # noqa: E402
from agent_bridge.adapters.codex import CodexAdapter, isolation_args   # noqa: E402
from agent_bridge.adapters.dsh import DshAdapter                # noqa: E402
from agent_bridge.adapters.opencode import OpenCodeAdapter      # noqa: E402
from agent_bridge.config import skill_file                      # noqa: E402
from agent_bridge.validate import validate                      # noqa: E402

TESTS = os.path.join(ROOT, "tests")
FAKE_SCRIPT = os.path.join(TESTS, "fake_script.py")
FAKE_REPLAY = os.path.join(TESTS, "fake_replay.py")
FIXTURES = os.path.join(TESTS, "fixtures")
SCHEMA = skill_file("schemas", "review.schema.json")
# 每个 adapter 的专用假 CLI（端到端测试用）
FAKE_CLIS = {"codex": "fake_codex.py", "claude": "fake_claude.py", "dsh": "fake_dsh.py",
             "opencode": "fake_opencode.py"}
REPLY = {"verdict": "approve", "summary": "ok", "issues": [], "questions": []}
REPLY_TEXT = json.dumps(REPLY, ensure_ascii=False)

for path in (FAKE_SCRIPT, FAKE_REPLAY):
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


def j(obj):
    return json.dumps(obj, ensure_ascii=False)


# 每个 adapter 一份“正常一轮”的脚本：会话事件 / 回复 / 完成事件
OK_SCRIPTS = {
    "codex": {"version": "codex-cli 0.172.0",
              "lines": [j({"type": "thread.started", "thread_id": "{SID}"}), j({"type": "turn.started"}),
                        j({"type": "turn.completed", "usage": {}})], "reply": REPLY_TEXT},
    "claude": {"version": "2.1.316 (Claude Code)",
               "lines": [j({"type": "system", "subtype": "init", "session_id": "{SID}"}),
                         j({"type": "result", "subtype": "success", "is_error": False, "session_id": "{SID}",
                            "structured_output": REPLY})]},
    "dsh": {"version": "0.2.2",
            "lines": [j({"type": "session", "sessionId": "{SID}"}), j({"type": "text", "text": REPLY_TEXT}),
                      j({"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}}),
                      j({"type": "final", "sessionId": "{SID}", "reason": {"kind": "completed"},
                         "text": REPLY_TEXT})]},
    "opencode": {"version": "1.19.6",
                 "lines": [j({"type": "step_start", "sessionID": "{SID}", "part": {}}),
                           j({"type": "text", "sessionID": "{SID}", "part": {"text": REPLY_TEXT}}),
                           j({"type": "step_finish", "sessionID": "{SID}", "part": {"reason": "stop"}})]},
}
# 每个 adapter 的“会话事件”：用来造冲突
SESSION_LINE = {
    "codex": lambda sid: j({"type": "thread.started", "thread_id": sid}),
    "claude": lambda sid: j({"type": "assistant", "session_id": sid}),
    "dsh": lambda sid: j({"type": "session", "sessionId": sid}),
    "opencode": lambda sid: j({"type": "text", "sessionID": sid, "part": {}}),
}
CLASSES = {"codex": CodexAdapter, "claude": ClaudeAdapter, "dsh": DshAdapter, "opencode": OpenCodeAdapter}


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-adapter-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.n = 0
        self._env = {}
        for k in ("FAKE_SCRIPT", "FAKE_SCRIPT_SID", "FAKE_SCRIPT_FORCE_SID", "FAKE_SCRIPT_LOG",
                  "FAKE_REPLAY_FILE", "FAKE_REPLAY_VERSION"):
            self._env[k] = os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def adapter(self, kind, bin_path=FAKE_SCRIPT, **cfg):
        return CLASSES[kind](dict({"adapter": kind, "bin": bin_path}, **cfg))

    def script(self, script):
        path = os.path.join(self.tmp, f"script{self.n}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(script, fh, ensure_ascii=False)
        os.environ["FAKE_SCRIPT"] = path

    def run_adapter(self, adapter, native=None, timeout=30, limits=None, on_session_id=None, observed=None,
                    spawned=None):
        self.n += 1
        if isinstance(adapter, CodexAdapter) and not getattr(adapter, "_review_args", None):
            # 通用回放脚本答不了 `mcp list`：直接给上只读审核的关闭参数（prepare_review 本身由 test_bridge 覆盖）
            adapter._review_args = isolation_args()
        rdir = os.path.join(self.tmp, f"r{self.n}")
        os.makedirs(rdir)
        seen = []
        req = RoundRequest(prompt="审核", project_dir=self.project, schema_path=SCHEMA,
                           reply_tmp=os.path.join(rdir, "reply.tmp.json"),
                           stdout_path=os.path.join(rdir, "stdout.jsonl"),
                           stderr_path=os.path.join(rdir, "stderr.log"), timeout_s=timeout,
                           native_session_id=native, limits=limits, observed=observed,
                           on_spawn=(spawned.append if spawned is not None else None),
                           on_session_id=on_session_id or (lambda sid: seen.append((sid, time.monotonic()))))
        result = adapter.run_round(req)
        result.seen = seen
        result.ended = time.monotonic()
        result.reply_path = req.reply_tmp
        return result

    def reply(self, result):
        with open(result.reply_path, encoding="utf-8") as fh:
            return json.load(fh)


class Characterize(Harness):
    """现状刻画：第二期的纯抽取（第 2 步）必须让这些测试原样通过。"""

    def test_ok_round_each_adapter(self):
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(script)
                r = self.run_adapter(self.adapter(kind))
                self.assertTrue(r.completed, r)
                self.assertEqual(r.native_session_id, "sid-new")
                self.assertEqual([s for s, _ in r.seen], ["sid-new"])   # 只回调一次
                self.assertEqual(self.reply(r), REPLY)
                self.assertIsNone(r.session_conflict)
                self.assertFalse(r.timed_out)

    def test_resume_echo_ok(self):
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(script)
                r = self.run_adapter(self.adapter(kind), native="sid-old")
                self.assertTrue(r.completed)
                self.assertEqual(r.native_session_id, "sid-old")
                self.assertEqual([s for s, _ in r.seen], ["sid-old"])

    def test_resume_wrong_id_is_conflict(self):
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(script)
                os.environ["FAKE_SCRIPT_FORCE_SID"] = "sid-other"
                try:
                    r = self.run_adapter(self.adapter(kind), native="sid-old")
                finally:
                    os.environ.pop("FAKE_SCRIPT_FORCE_SID")
                self.assertEqual(r.session_conflict["first"], "sid-old")
                self.assertEqual(r.session_conflict["got"], "sid-other")
                self.assertIsNone(r.native_session_id)   # 预期 ID 没有被确认过
                self.assertEqual(r.seen, [])
                self.assertFalse(r.timed_out)

    def test_second_id_in_same_round_stops_immediately(self):
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                lines = [SESSION_LINE[kind]("{SID}"), SESSION_LINE[kind]("sid-second")]
                self.script({"version": script.get("version", ""), "lines": lines, "sleep": {"1": 60}})
                start = time.monotonic()
                r = self.run_adapter(self.adapter(kind), timeout=50)
                self.assertLess(time.monotonic() - start, 40)   # 立即停止，不等超时
                self.assertEqual(r.session_conflict, {"first": "sid-new", "got": "sid-second",
                                                      "event": json.loads(lines[1])["type"]})
                self.assertEqual(r.native_session_id, "sid-new")
                self.assertFalse(r.timed_out)

    def test_resume_without_echo_has_no_session(self):
        """续接时执行方没回显任何会话 ID：native_session_id 为空（core 据此报 no_session_id）。"""
        silent = {
            "codex": {"lines": [j({"type": "turn.completed"})], "reply": REPLY_TEXT},
            "claude": {"version": "2.1.316", "lines": [j({"type": "result", "subtype": "success", "is_error": False,
                                                          "structured_output": REPLY})]},
            "dsh": {"version": "0.2.2", "lines": [j({"type": "status", "phase": "turn_end",
                                                     "reason": {"kind": "completed"}}),
                                                  j({"type": "final", "text": REPLY_TEXT})]},
            "opencode": {"lines": [j({"type": "text", "part": {"text": REPLY_TEXT}}),
                                   j({"type": "step_finish", "part": {"reason": "stop"}})]},
        }
        for kind, script in silent.items():
            with self.subTest(kind):
                self.script(script)
                r = self.run_adapter(self.adapter(kind), native="sid-old")
                self.assertIsNone(r.native_session_id)
                self.assertEqual(r.seen, [])

    def test_session_id_persisted_while_running(self):
        """首个会话 ID 在执行方还在运行时就回调（尽早落盘），不是等进程结束。"""
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(dict(script, sleep={"0": 1.5}))
                r = self.run_adapter(self.adapter(kind))
                self.assertEqual(len(r.seen), 1)
                self.assertGreater(r.ended - r.seen[0][1], 1.0)

    def test_completion_conditions(self):
        cases = {
            "codex": {"lines": [j({"type": "thread.started", "thread_id": "{SID}"})], "reply": REPLY_TEXT},
            "claude": {"version": "2.1.316", "lines": OK_SCRIPTS["claude"]["lines"] +
                       [OK_SCRIPTS["claude"]["lines"][1]]},   # 两条 result
            "dsh": {"version": "0.2.2", "lines": [j({"type": "session", "sessionId": "{SID}"}),
                                                  j({"type": "final", "sessionId": "{SID}",
                                                     "reason": {"kind": "error"}, "text": REPLY_TEXT})]},
            "opencode": {"lines": [j({"type": "text", "sessionID": "{SID}", "part": {"text": REPLY_TEXT}}),
                                   j({"type": "step_finish", "sessionID": "{SID}", "part": {"reason": "length"}})]},
        }
        for kind, script in cases.items():
            with self.subTest(kind):
                self.script(script)
                r = self.run_adapter(self.adapter(kind))
                self.assertFalse(r.completed)
                self.assertEqual(r.native_session_id, "sid-new")

    def test_non_object_frames_ignored(self):
        """合法 JSON 但不是对象的帧：所有 adapter 都忽略，诊断里记一条（带计数），不算读取失败。"""
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(dict(script, lines=["[1, 2]", "42", '"s"'] + script["lines"]))
                r = self.run_adapter(self.adapter(kind))
                self.assertTrue(r.completed, r)
                self.assertIsNone(r.error)
                notes = [d for d in r.diagnostics if d.get("type") == "non_object_frame"]
                self.assertEqual(len(notes), 1)
                self.assertEqual(notes[0]["count"], 3)

    def test_stdout_logged_byte_for_byte(self):
        """stdout 按原始字节落盘：无效 UTF-8 不被替换成 U+FFFD。"""
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(dict(script, raw=["ff fe 0a"]))
                r = self.run_adapter(self.adapter(kind))
                self.assertTrue(r.completed)
                with open(os.path.join(os.path.dirname(r.reply_path), "stdout.jsonl"), "rb") as fh:
                    self.assertTrue(fh.read().startswith(b"\xff\xfe\n"))

    def test_timeout(self):
        for kind, script in OK_SCRIPTS.items():
            with self.subTest(kind):
                self.script(dict(script, lines=script["lines"][:1], sleep={"0": 60}))
                start = time.monotonic()
                r = self.run_adapter(self.adapter(kind), timeout=1)
                self.assertTrue(r.timed_out)
                self.assertFalse(r.completed)
                self.assertLess(time.monotonic() - start, 30)

    # --- 版本门槛（第 5 步：一套策略，按 adapter 声明）---

    def version(self, kind, text, **cfg):
        self.script({"version": text})
        return self.adapter(kind, **cfg).version_check()

    def test_probe_failure_never_overridable(self):
        for kind in CLASSES:
            with self.subTest(kind):
                r = self.version(kind, "garbage", allow_unverified_version=True)
                self.assertEqual((r["status"], r["code"]), ("blocked", "version_probe_failed"))

    def test_version_policies(self):
        cases = [
            # (adapter, 版本, 覆盖, 结果)
            ("codex", "codex-cli 0.172.0", False, "ok"),
            ("codex", "codex-cli 0.180.1", False, "allowed"),   # 更新的发行线：放行并提醒
            ("codex", "codex-cli 0.171.9", False, "blocked"),
            ("codex", "codex-cli 0.171.9", True, "blocked"),    # 覆盖改变不了 Codex 的下限
            ("claude", "2.1.316 (Claude Code)", False, "ok"),
            ("claude", "2.1.400 (Claude Code)", False, "ok"),
            ("claude", "2.1.300 (Claude Code)", False, "blocked"),
            ("claude", "2.2.0 (Claude Code)", False, "blocked"),
            ("claude", "3.0.0 (Claude Code)", True, "allowed"),
            ("dsh", "0.2.2-rc.5", False, "ok"),
            ("dsh", "0.2.2", False, "ok"),
            ("dsh", "0.2.2-rc.4", False, "blocked"),            # 预发行按语义化版本比较
            ("dsh", "0.2.1-rc.5", True, "allowed"),
            ("opencode", "1.19.6", False, "ok"),
            ("opencode", "1.19.5", False, "blocked"),
            ("opencode", "1.20.0", False, "blocked"),
            ("opencode", "2.0.14", True, "allowed"),
        ]
        for kind, text, override, want in cases:
            with self.subTest(kind=kind, version=text, override=override):
                cfg = {"allow_unverified_version": True} if override else {}
                r = self.version(kind, text, **cfg)
                self.assertEqual(r["status"], want, r)
                if want != "ok":
                    self.assertEqual(r["code"], "version_unverified")

    def test_dsh_permission_flags_follow_the_same_probe(self):
        a = self.adapter("dsh", allow_unverified_version=True)
        req = RoundRequest(prompt="", project_dir=self.project, schema_path=SCHEMA, reply_tmp="r",
                           stdout_path="o", stderr_path="e", timeout_s=1)
        self.assertIn("--permission-mode", a.build_cmd(req, "p.yml", True))
        self.assertNotIn("--permission-mode", a.build_cmd(req, "p.yml", False))
        for text, flags in (("0.2.2", True), ("0.2.2-rc.5", True), ("0.2.1-rc.5", False)):
            self.script({"version": text})
            a = self.adapter("dsh", allow_unverified_version=True)
            a.version_check()
            self.assertEqual(a.flags_supported(), flags, text)
        self.assertEqual(a.env("review")["DSH_PERMISSION_MODE"], "read-only")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class RunnerLimitsAndTermination(Harness):
    """第 4 步：输出上限、进程终止状态、单一写入者、中断。用 codex adapter（事件最简单）代表所有 adapter。"""

    def setUp(self):
        super().setUp()
        self.pidfile = os.path.join(self.tmp, "child.pid")
        os.environ["FAKE_SCRIPT_CHILD"] = self.pidfile

    def tearDown(self):
        os.environ.pop("FAKE_SCRIPT_CHILD", None)
        if os.path.exists(self.pidfile):
            with open(self.pidfile) as fh:
                pid = int(fh.read())
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, 9)
        super().tearDown()

    def child_pid(self):
        with open(self.pidfile) as fh:
            return int(fh.read())

    def test_normal_round_reports_clean_cleanup(self):
        self.script(OK_SCRIPTS["codex"])
        spawned = []
        r = self.run_adapter(self.adapter("codex"), spawned=spawned)
        self.assertTrue(r.completed)
        self.assertEqual(r.stop_reason, "completed")
        self.assertIn(r.cleanup["state"], ("gone", "zombies_only"))
        self.assertEqual(spawned[0]["pgid"], r.cleanup["pgid"])

    def test_stdout_frame_without_newline_hits_frame_limit(self):
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1],
                         flood={"stream": "stdout", "bytes": 300000}, hang=60))
        start = time.monotonic()
        r = self.run_adapter(self.adapter("codex"), limits={"frame": 100000, "stdout": 10 << 20})
        self.assertLess(time.monotonic() - start, 20)
        self.assertEqual(r.stop_reason, "output_limit_exceeded")
        self.assertEqual(r.output_limit["limit"], "frame")
        self.assertFalse(r.completed)
        self.assertFalse(r.timed_out)
        self.assertIn(r.cleanup["state"], ("gone", "zombies_only"))

    def test_stdout_total_limit_keeps_evidence_within_limit(self):
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1],
                         flood={"stream": "stdout", "bytes": 400000, "newline": True}, hang=60))
        r = self.run_adapter(self.adapter("codex"), limits={"stdout": 200000, "frame": 10 << 20})
        self.assertEqual((r.stop_reason, r.output_limit["stream"], r.output_limit["limit"]),
                         ("output_limit_exceeded", "stdout", "stdout"))
        size = os.path.getsize(os.path.join(os.path.dirname(r.reply_path), "stdout.jsonl"))
        self.assertEqual(size, 200000)

    def test_stderr_flood(self):
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1],
                         flood={"stream": "stderr", "bytes": 300000}, hang=60))
        r = self.run_adapter(self.adapter("codex"), limits={"stderr": 100000})
        self.assertEqual((r.stop_reason, r.output_limit["stream"]), ("output_limit_exceeded", "stderr"))
        self.assertEqual(os.path.getsize(os.path.join(os.path.dirname(r.reply_path), "stderr.log")), 100000)

    def test_limit_after_valid_reply_still_fails(self):
        self.script(dict(OK_SCRIPTS["codex"], flood={"stream": "stderr", "bytes": 300000}, hang=60))
        r = self.run_adapter(self.adapter("codex"), limits={"stderr": 100000})
        self.assertEqual(r.stop_reason, "output_limit_exceeded")
        self.assertIsNotNone(r.output_limit)

    def test_conflict_outranks_limit_and_timeout(self):
        lines = [SESSION_LINE["codex"]("{SID}"), SESSION_LINE["codex"]("sid-second")]
        self.script({"lines": lines, "flood": {"stream": "stderr", "bytes": 300000}, "hang": 60})
        r = self.run_adapter(self.adapter("codex"), limits={"stderr": 100000}, timeout=1)
        self.assertEqual(r.stop_reason, "session_mismatch")
        self.assertFalse(r.timed_out)

    def test_child_ignoring_term_is_killed(self):
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1],
                         child={"ignore_term": True}, hang=60))
        r = self.run_adapter(self.adapter("codex"), timeout=1)
        self.assertTrue(r.timed_out)
        self.assertIn("KILL", r.cleanup["signals"])
        self.assertIn(r.cleanup["state"], ("gone", "zombies_only"))
        time.sleep(0.3)
        self.assertFalse(alive(self.child_pid()))

    def test_leftover_child_after_normal_exit_is_stopped(self):
        self.script(dict(OK_SCRIPTS["codex"], child={"ignore_term": False}))
        r = self.run_adapter(self.adapter("codex"))
        self.assertIn(r.cleanup["state"], ("gone", "zombies_only"))
        time.sleep(0.3)
        self.assertFalse(alive(self.child_pid()))

    def test_escaped_process_holding_pipe_is_unverified(self):
        """子进程用 setsid 逃出进程组、还占着 stdout：组没了，但不能确认执行方都停了。"""
        self.script(dict(OK_SCRIPTS["codex"], child={"setsid": True}))
        start = time.monotonic()
        r = self.run_adapter(self.adapter("codex"))
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(r.cleanup["state"], "unverified")
        self.assertEqual(r.cleanup.get("detail"), "pipe_held")
        self.assertIn("管道仍被占用", r.error)
        self.assertFalse(r.completed)

    def test_timeout_enforced_while_persistence_blocks(self):
        """on_session_id 落盘卡住时，超时照样按期执行（看门狗不等主线程）。"""
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1], hang=60))
        start = time.monotonic()
        r = self.run_adapter(self.adapter("codex"), timeout=1, on_session_id=lambda sid: time.sleep(4))
        elapsed = time.monotonic() - start
        self.assertTrue(r.timed_out)
        self.assertLess(elapsed, 8)
        self.assertEqual(r.native_session_id, "sid-new")
        self.assertIn(r.cleanup["state"], ("gone", "zombies_only"))

    def _interrupt_after(self, seconds, repeat=None):
        def boom(_signum, _frame):
            raise KeyboardInterrupt
        old = signal.signal(signal.SIGALRM, boom)
        signal.setitimer(signal.ITIMER_REAL, seconds, repeat or 0)
        return old

    def _stop_timer(self, old):
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)

    def test_interrupt_stops_worker_and_reports_cleanup(self):
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1], hang=60))
        observed = {}
        old = self._interrupt_after(0.5)
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.run_adapter(self.adapter("codex"), observed=observed)
        finally:
            self._stop_timer(old)
        self.assertEqual(observed["stop_reason"], "signal")
        self.assertIn(observed["cleanup"]["state"], ("gone", "zombies_only"))

    def test_second_interrupt_during_cleanup_does_not_abandon_it(self):
        self.script(dict(OK_SCRIPTS["codex"], lines=OK_SCRIPTS["codex"]["lines"][:1],
                         child={"ignore_term": True}, hang=60))
        observed = {}
        old = self._interrupt_after(0.5, repeat=1.0)   # 第一次中断后每秒再来一次
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.run_adapter(self.adapter("codex"), observed=observed)
        finally:
            self._stop_timer(old)
        self.assertIn(observed["cleanup"]["state"], ("gone", "zombies_only"))
        time.sleep(0.3)
        self.assertFalse(alive(self.child_pid()))


class RunnerEdgeCases(unittest.TestCase):
    """codex-mac 验收时复现的三个运行器边界问题（2026-11-27）。直接调用 run_stream，用 python -c 当执行方。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-edge-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_stream(self, code, on_event=None, **settings):
        from agent_bridge.adapters import runner
        req = RoundRequest(prompt="", project_dir=self.tmp, schema_path="", reply_tmp="",
                           stdout_path=os.path.join(self.tmp, "out"), stderr_path=os.path.join(self.tmp, "err"),
                           timeout_s=30, **settings)
        seen = []
        run = runner.run_stream(req, [sys.executable, "-c", code], dict(os.environ),
                                on_event or (lambda e, _r: seen.append(e)))
        return run, seen

    def size(self, name):
        return os.path.getsize(os.path.join(self.tmp, name))

    def test_exactly_at_stdout_limit_then_more(self):
        code = "import os,time; os.write(1, b'{\"n\": 1}\\n'); time.sleep(0.3); os.write(1, b'{\"n\": 2}\\n')"
        run, seen = self.run_stream(code, limits={"stdout": 9})
        self.assertEqual(run.stop_reason, "output_limit_exceeded")
        self.assertEqual(run.output_limit["stream"], "stdout")
        self.assertEqual(self.size("out"), 9)
        self.assertEqual(seen, [{"n": 1}])          # 限额以外的事件不交给 adapter

    def test_exactly_at_stdout_limit_and_stop_is_fine(self):
        run, seen = self.run_stream("import os; os.write(1, b'{\"n\": 1}\\n')", limits={"stdout": 9})
        self.assertEqual(run.stop_reason, "completed")
        self.assertIsNone(run.output_limit)
        self.assertEqual(seen, [{"n": 1}])

    def test_exactly_at_stderr_limit_then_more(self):
        code = "import os,time; os.write(2, b'abcd'); time.sleep(0.3); os.write(2, b'efgh')"
        run, _ = self.run_stream(code, limits={"stderr": 4})
        self.assertEqual((run.stop_reason, run.output_limit["stream"]), ("output_limit_exceeded", "stderr"))
        self.assertEqual(self.size("err"), 4)

    def test_exactly_at_stderr_limit_and_stop_is_fine(self):
        run, _ = self.run_stream("import os; os.write(2, b'abcd')", limits={"stderr": 4})
        self.assertEqual(run.stop_reason, "completed")

    def test_complete_oversized_line_is_stopped_before_parsing(self):
        line = json.dumps({"message": "f" * 64})
        run, seen = self.run_stream(f"print({line!r})", limits={"frame": 32})
        self.assertEqual((run.stop_reason, run.output_limit["limit"]), ("output_limit_exceeded", "frame"))
        self.assertEqual(seen, [])

    def test_oversized_last_line_without_newline(self):
        line = json.dumps({"message": "f" * 64})
        run, seen = self.run_stream(f"import sys; sys.stdout.write({line!r})", limits={"frame": 32})
        self.assertEqual(run.output_limit["limit"], "frame")
        self.assertEqual(seen, [])

    def test_interrupt_between_reader_starts_is_not_pipe_held(self):
        """codex-mac 复测发现：stdout 读线程已启动、stderr 还没启动时被中断，不能把没启动的那条流当成“管道被占着”。
        按每种部分启动的顺序都试一遍。"""
        from unittest import mock
        real_start = threading.Thread.start
        for stop_before in ("read_stderr", "feed", "watchdog"):
            with self.subTest(stop_before=stop_before):
                names = []

                def start(thread, stop_before=stop_before, names=names):
                    name = getattr(getattr(thread, "_target", None), "__name__", "")
                    if name == stop_before and "read_stdout" in names:
                        raise KeyboardInterrupt
                    real_start(thread)
                    names.append(name)

                observed = {}
                begin = time.monotonic()
                with mock.patch.object(threading.Thread, "start", start):
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_stream("import time; time.sleep(60)", observed=observed)
                self.assertLess(time.monotonic() - begin, 8)
                self.assertIn(observed["cleanup"]["state"], ("gone", "zombies_only"), observed)
                self.assertNotEqual(observed["cleanup"].get("detail"), "pipe_held")

    def test_late_reader_closes_held_pipes_without_touching_evidence(self):
        """管道被逃出进程组的进程占着时：运行器有界返回（pipe_held），不抢关读线程正在读的管道；
        占用者退出、读线程读到 EOF 后由读线程关闭 stdout / stderr 管道；迟到的输出不写进已关闭的证据日志。"""
        from unittest import mock
        from agent_bridge.adapters import runner
        pidfile = os.path.join(self.tmp, "escaped.pid")
        child = ("import os,signal,time\n"
                 "def bye(*_):\n"
                 "    os.write(1, b'{\"late\": 1}\\n'); os.write(2, b'late'); os._exit(0)\n"
                 "signal.signal(signal.SIGTERM, bye)\n"
                 "time.sleep(120)\n")
        code = ("import subprocess,sys\n"
                f"p = subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
                f"with open({pidfile!r}, 'w') as fh:\n"
                "    fh.write(str(p.pid))\n")

        def read(name):
            with open(os.path.join(self.tmp, name), "rb") as fh:
                return fh.read()

        pid, exited = None, False
        try:
            with mock.patch.object(runner, "READER_JOIN", 1):
                begin = time.monotonic()
                run, seen = self.run_stream(code)
                self.assertLess(time.monotonic() - begin, 15)
            with open(pidfile) as fh:
                pid = int(fh.read())
            self.assertTrue(run.pipe_held)
            self.assertEqual((run.cleanup["state"], run.cleanup.get("detail")), ("unverified", "pipe_held"))
            # 读线程还阻塞在读：主线程没有抢关
            self.assertFalse(run.proc.stdout.closed)
            self.assertFalse(run.proc.stderr.closed)
            self.assertTrue(run.proc.stdin.closed)
            # 返回时的证据和结果（日志里可能已有执行方的正常输出，不假定为空）
            before = {"out": read("out"), "err": read("err"), "seen": list(seen), "error": run.error,
                      "stop_reason": run.stop_reason, "output_limit": run.output_limit,
                      "diag": [dict(d) for d in run.diag]}
            os.kill(pid, signal.SIGTERM)       # 占用者写一点迟到输出后退出，读线程随之读到 EOF
            end = time.monotonic() + 10
            while time.monotonic() < end and not (run.proc.stdout.closed and run.proc.stderr.closed):
                time.sleep(0.05)
            self.assertTrue(run.proc.stdout.closed)
            self.assertTrue(run.proc.stderr.closed)
            exited = True                      # 占用者已退出（管道到了 EOF）：清理时不再按旧 PID 发信号
            # 证据在返回时已冻结：迟到的输出不写日志、不交给 adapter、不改动结果
            after = {"out": read("out"), "err": read("err"), "seen": list(seen), "error": run.error,
                     "stop_reason": run.stop_reason, "output_limit": run.output_limit,
                     "diag": [dict(d) for d in run.diag]}
            self.assertEqual(after, before)
        finally:
            if not exited:
                if pid is None and os.path.exists(pidfile):
                    with open(pidfile) as fh:
                        text = fh.read()
                    pid = int(text) if text.isdigit() else None
                if pid is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    def test_interrupt_during_on_spawn_keeps_interrupt_and_cleanup(self):
        def boom(_info):
            raise KeyboardInterrupt
        observed = {}
        start = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            self.run_stream("import time; time.sleep(60)", on_spawn=boom, observed=observed)
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(observed["stop_reason"], "signal")
        self.assertIn(observed["cleanup"]["state"], ("gone", "zombies_only"))


def fixture_dirs(kind):
    return sorted(d for d in glob.glob(os.path.join(FIXTURES, kind, "*"))
                  if os.path.isfile(os.path.join(d, "round1.jsonl")))


class Replay(Harness):
    """回放真实 CLI 样本：首轮拿到会话 ID、续接回显同一 ID、两轮都完成且回复符合 schema。"""

    def test_replay_fixtures(self):
        with open(SCHEMA, encoding="utf-8") as fh:
            schema = json.load(fh)
        for kind in CLASSES:
            for d in fixture_dirs(kind):
                version = os.path.basename(d)
                with self.subTest(kind=kind, version=version):
                    os.environ["FAKE_REPLAY_VERSION"] = version
                    adapter = self.adapter(kind, bin_path=FAKE_REPLAY)
                    os.environ["FAKE_REPLAY_FILE"] = os.path.join(d, "round1.jsonl")
                    r1 = self.run_adapter(adapter)
                    self.assertTrue(r1.completed, (r1.error, r1.diagnostics))
                    self.assertTrue(r1.native_session_id)
                    self.assertEqual(validate(self.reply(r1), schema), [])
                    second = os.path.join(d, "round2.jsonl")
                    if os.path.exists(second):
                        os.environ["FAKE_REPLAY_FILE"] = second
                        r2 = self.run_adapter(adapter, native=r1.native_session_id)
                        self.assertTrue(r2.completed, (r2.error, r2.diagnostics))
                        self.assertIsNone(r2.session_conflict)
                        self.assertEqual(r2.native_session_id, r1.native_session_id)
                        self.assertEqual(validate(self.reply(r2), schema), [])


class Registry(unittest.TestCase):
    """注册表在导入时校验声明。"""

    def make(self, **kw):
        from agent_bridge.adapters.spec import AdapterSpec, TaskSpec, VersionPolicy
        base = dict(id="x", agent="x", bin_names=("x",), reply_protocol="text_json",
                    tasks={"review": TaskSpec("sandbox", "flags")},
                    version_policy=VersionPolicy(floors=("1.0.0",)))
        base.update(kw)
        return type("X", (), {"spec": AdapterSpec(**base)})

    def test_rejects_bad_declarations(self):
        from agent_bridge.adapters.spec import RegistryError, TaskSpec, VersionPolicy, build_registry
        bad = [
            [self.make(), self.make()],                                              # 重复 ID
            [self.make(setup_aliases={"y": {}}), self.make(id="y")],                 # 别名和 ID 冲突
            [self.make(tasks={"deploy": TaskSpec("sandbox", "f")})],                 # 未知任务
            [self.make(tasks={"implement": TaskSpec("vibes", "f")})],                # 不认识的隔离机制
            [self.make(tasks={"review": TaskSpec("sandbox", "")})],                  # 缺权限启动配置
            [self.make(reply_protocol="guess")],
            [self.make(version_policy=VersionPolicy(floors=("1.0.0", "1.0.5")))],    # 同一发行线两个下限
            [self.make(version_policy=VersionPolicy(floors=()))],
        ]
        for classes in bad:
            with self.subTest(classes=[c.spec for c in classes]):
                with self.assertRaises(RegistryError):
                    build_registry(classes)

    def test_builtin_declarations(self):
        from agent_bridge.adapters import SETUP_ALIASES
        self.assertEqual(SETUP_ALIASES, {"deepseek": "dsh", "deepseek-oc": "opencode"})
        for kind, cls in REGISTRY.items():
            for task, tspec in cls.spec.tasks.items():
                self.assertIn(tspec.isolation, ("sandbox", "tool_permissions"), (kind, task))
        self.assertEqual({k: c.spec.agent for k, c in REGISTRY.items()},
                         {"codex": "codex", "claude": "claude", "dsh": "deepseek", "opencode": "opencode"})


class Contract(unittest.TestCase):
    def test_every_registered_adapter_has_fake_and_fixture(self):
        for kind in REGISTRY:
            with self.subTest(kind):
                self.assertIn(kind, FAKE_CLIS, "新 adapter 要在 tests/ 里加假 CLI，并登记到 FAKE_CLIS")
                self.assertTrue(os.path.exists(os.path.join(TESTS, FAKE_CLIS[kind])))
                self.assertTrue(fixture_dirs(kind),
                                f"{kind} 没有真实样本：用 tests/capture_fixtures.py 采集")
                self.assertIn(kind, OK_SCRIPTS, "新 adapter 要在 OK_SCRIPTS 里加一份刻画脚本")


if __name__ == "__main__":
    unittest.main()
