"""adapter 层的刻画测试：直接调用 adapter.run_round，锁住各执行方现有的事件处理行为。

- Characterize：用 fake_script.py 按脚本输出，逐条刻画会话 ID 来源、冲突、完成条件、畸形帧、版本门槛。
- Replay：回放 tests/fixtures/<adapter>/<版本>/ 里的真实 CLI 样本（首轮 + 续接）。
- Contract：每个登记的 adapter 都必须有假 CLI 和至少一份真实样本。

运行：python3 -m unittest tests.test_adapters -v
"""

import glob
import json
import os
import stat
import sys
import tempfile
import shutil
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge.adapters import REGISTRY                      # noqa: E402
from agent_bridge.adapters.base import RoundRequest             # noqa: E402
from agent_bridge.adapters.claude import ClaudeAdapter          # noqa: E402
from agent_bridge.adapters.codex import CodexAdapter            # noqa: E402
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
    "codex": {"lines": [j({"type": "thread.started", "thread_id": "{SID}"}), j({"type": "turn.started"}),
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
    "opencode": {"lines": [j({"type": "step_start", "sessionID": "{SID}", "part": {}}),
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

    def run_adapter(self, adapter, native=None, timeout=30):
        self.n += 1
        rdir = os.path.join(self.tmp, f"r{self.n}")
        os.makedirs(rdir)
        seen = []
        req = RoundRequest(prompt="审核", project_dir=self.project, schema_path=SCHEMA,
                           reply_tmp=os.path.join(rdir, "reply.tmp.json"),
                           stdout_path=os.path.join(rdir, "stdout.jsonl"),
                           stderr_path=os.path.join(rdir, "stderr.log"), timeout_s=timeout,
                           native_session_id=native,
                           on_session_id=lambda sid: seen.append((sid, time.monotonic())))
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

    # --- 版本门槛（第 5 步统一前的现状差异）---

    def test_claude_unverified_override_accepts_unparsable(self):
        self.script({"version": "garbage"})
        self.assertTrue(self.adapter("claude").check())   # 默认拒绝
        problems = self.adapter("claude", allow_unverified_version=True).check()
        self.assertFalse([p for p in problems if "版本" in p])   # 覆盖后连无法解析的输出也放行

    def test_dsh_unverified_override_still_rejects_unparsable(self):
        self.script({"version": "garbage"})
        self.assertTrue(self.adapter("dsh", allow_unverified_version=True).check())

    def test_dsh_permission_flags_depend_on_probe(self):
        a = self.adapter("dsh")
        req = RoundRequest(prompt="", project_dir=self.project, schema_path=SCHEMA, reply_tmp="r",
                           stdout_path="o", stderr_path="e", timeout_s=1)
        self.assertIn("--permission-mode", a.build_cmd(req, "p.yml", (0, 2, 2)))
        self.assertNotIn("--permission-mode", a.build_cmd(req, "p.yml", None))   # 探测失败：只靠环境变量
        self.assertNotIn("--permission-mode", a.build_cmd(req, "p.yml", (0, 2, 1)))
        self.assertEqual(a.env("review")["DSH_PERMISSION_MODE"], "read-only")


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
