"""agent-bridge 端到端测试（用假的 codex，不消耗额度）。

运行：python3 -m unittest discover -s tests -v
"""

import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "scripts", "agent-bridge")
FAKE = os.path.join(ROOT, "tests", "fake_codex.py")
PANDOC = shutil.which("pandoc") or os.path.expanduser("~/.local/bin/pandoc")


class Bridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-test-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.log = os.path.join(self.tmp, "codex.log")
        self.env = dict(os.environ, AGENT_BRIDGE_CONFIG=os.path.join(self.tmp, "cfg", "config.json"),
                        FAKE_CODEX_LOG=self.log, FAKE_CODEX_MODE="ok")
        self.env.pop("AGENT_BRIDGE_HOME", None)
        os.chmod(FAKE, os.stat(FAKE).st_mode | stat.S_IXUSR)
        args = ["setup", "--non-interactive", "--workers", "codex", "--bin", f"codex={FAKE}",
                "--model", "codex=gpt-test", "--effort", "codex=high", "--data-dir", "data",
                "--recent-hours", "12"]
        if os.access(PANDOC, os.X_OK):
            args += ["--pandoc", PANDOC]
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        self.data = os.path.join(self.tmp, "cfg", "data")  # 相对路径以配置文件目录为基准
        self.req = self.write("req.md", "# 请审核计划\n\n内容")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def run_cli(self, *args, mode=None, env=None):
        e = dict(self.env, **(env or {}))
        if mode:
            e["FAKE_CODEX_MODE"] = mode
        p = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=e, timeout=60)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        return p.returncode, events or p.stdout + p.stderr

    def send(self, *extra, session="s1", mode=None):
        return self.run_cli("send", "--project", self.project, "--request-file", self.req,
                            "--host-session", session, *extra, mode=mode)

    def calls(self):
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    # ------------------------------------------------------------------

    def test_data_dir_priority(self):
        rc, ev = self.run_cli("doctor")
        self.assertEqual(ev[0]["data_dir"], self.data)
        rc, ev = self.run_cli("doctor", env={"AGENT_BRIDGE_HOME": os.path.join(self.tmp, "envdir")})
        self.assertEqual(ev[0]["data_dir"], os.path.join(self.tmp, "envdir"))
        rc, ev = self.run_cli("--data-dir", os.path.join(self.tmp, "cli"), "doctor",
                              env={"AGENT_BRIDGE_HOME": os.path.join(self.tmp, "envdir")})
        self.assertEqual(ev[0]["data_dir"], os.path.join(self.tmp, "cli"))

    def test_send_and_resume_same_session(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        self.assertEqual([e["event"] for e in ev], ["accepted", "final"])
        run_id, sid = ev[1]["run_id"], ev[1]["native_session_id"]
        self.assertEqual(ev[1]["verdict"], "needs_changes")
        self.assertTrue(os.path.exists(ev[1]["reply_md"]))
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[argv.index("-C") + 1], os.path.realpath(self.project))
        self.assertIn("gpt-test", argv)
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertIn("请审核计划", self.calls()[0]["stdin"])

        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1")
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["native_session_id"], sid)
        argv = self.calls()[1]["argv"]
        self.assertLess(argv.index("-s"), argv.index("resume"))
        self.assertLess(argv.index("-C"), argv.index("resume"))
        self.assertEqual(argv[-2], sid)
        rc, ev = self.run_cli("find", "--host-session", "s1")
        self.assertEqual(ev[0]["run_id"], run_id)

    def test_bound_session_needs_user(self):
        self.assertEqual(self.send()[0], 0)
        rc, ev = self.send()
        self.assertEqual(rc, 3)
        self.assertEqual(ev[0]["code"], "binding_exists")
        rc, ev = self.send("--new")
        self.assertEqual(rc, 0, ev)

    def test_recent_runs_from_other_conversation_needs_user(self):
        self.assertEqual(self.send(session="old")[0], 0)
        rc, ev = self.send(session="changed-id")
        self.assertEqual(rc, 3)
        self.assertEqual(ev[0]["code"], "recent_runs")
        self.assertEqual(len(ev[0]["runs"]), 1)
        rc, ev = self.send("--new", session="changed-id")
        self.assertEqual(rc, 0)

    def test_literal_session_placeholder_is_ignored(self):
        rc, ev = self.send(session="${CLAUDE_SESSION_ID}")
        self.assertEqual(rc, 0)
        rc, ev = self.run_cli("list")
        self.assertIsNone(ev[0]["runs"][0]["host_session"])

    def test_failures_are_recorded_not_retried(self):
        cases = {"bad_json": "bad_json", "schema_invalid": "schema_invalid",
                 "no_complete": "not_completed", "fail": "exit_code", "exit_before_uuid": "no_session_id"}
        for i, (mode, code) in enumerate(cases.items()):
            rc, ev = self.send("--new", session=f"f{i}", mode=mode)
            self.assertEqual(rc, 1, (mode, ev))
            self.assertEqual(ev[-1]["status"], "failed")
            self.assertEqual(ev[-1]["error"]["code"], code, mode)
        self.assertEqual(len(self.calls()), len(cases))  # 每次只调用一次，不重试

    def test_timeout(self):
        rc, ev = self.send("--timeout-minutes", "0.03", mode="timeout")
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["status"], "timeout")

    def test_mismatch_and_no_native_session(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, mode="mismatch")
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")
        rc, ev = self.send("--new", session="x", mode="exit_before_uuid")
        rc, ev = self.run_cli("resume", "--run", ev[-1]["run_id"], "--request-file", self.req)
        self.assertEqual(rc, 3)
        self.assertEqual(ev[0]["code"], "no_native_session")

    def test_mismatch_stops_immediately(self):
        rc, ev = self.send()
        rc, ev = self.run_cli("resume", "--run", ev[-1]["run_id"], "--request-file", self.req,
                              "--timeout-minutes", "1", mode="mismatch_hang")
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")

    def test_launch_failure_still_emits_final(self):
        bad = os.path.join(self.tmp, "not-a-binary")
        os.makedirs(bad)  # 目录可“执行”但无法启动
        cfg_path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["codex"]["bin"] = bad
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.send()
        self.assertEqual(rc, 1, ev)
        self.assertEqual(ev[-1]["event"], "final")
        self.assertEqual(ev[-1]["error"]["code"], "launch_failed")
        rc, ev = self.run_cli("list")
        self.assertEqual(ev[0]["runs"][0]["status"], "failed")

    def test_model_override_is_per_round(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--model", "other", "--effort", "low")
        self.run_cli("resume", "--run", run_id, "--request-file", self.req)
        argv2, argv3 = self.calls()[1]["argv"], self.calls()[2]["argv"]
        self.assertIn("other", argv2)
        self.assertIn('model_reasoning_effort="low"', argv2)
        self.assertIn("gpt-test", argv3)
        self.assertIn('model_reasoning_effort="high"', argv3)

    def test_first_setup_requires_data_dir(self):
        env = {"AGENT_BRIDGE_CONFIG": os.path.join(self.tmp, "fresh", "config.json")}
        rc, ev = self.run_cli("setup", "--non-interactive", "--bin", f"codex={FAKE}", env=env)
        self.assertEqual(rc, 2)
        self.assertEqual(ev[0]["code"], "data_dir_required")
        self.assertFalse(os.path.exists(env["AGENT_BRIDGE_CONFIG"]))
        rc, ev = self.run_cli("setup", "--non-interactive", "--bin", f"codex={FAKE}",
                              "--data-dir", os.path.join(self.tmp, "mine"), env=env)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["data_dir"], os.path.join(self.tmp, "mine"))

    def test_bad_cleanup_values_rejected(self):
        rc, ev = self.run_cli("clean", "--older-than", "nan")
        self.assertEqual(rc, 2)
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--bin", f"codex={FAKE}",
                              "--cleanup", "auto", "--keep-days", "-3")
        self.assertEqual(rc, 2)
        self.assertEqual(ev[0]["code"], "bad_argument")

    def test_timeout_kills_whole_process_group(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        rc, ev = self.run_cli("send", "--project", self.project, "--request-file", self.req,
                              "--timeout-minutes", "0.03", mode="orphan", env={"FAKE_CODEX_CHILD": pidfile})
        self.assertEqual(ev[-1]["status"], "timeout", ev)
        with open(pidfile) as fh:
            pid = int(fh.read())
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_bad_timeout_rejected_before_dispatch(self):
        for bad in ("nan", "inf", "0", "-1"):
            rc, ev = self.send("--timeout-minutes", bad)
            self.assertEqual(rc, 2, bad)
            self.assertEqual(ev[0]["code"], "bad_argument")
        rc, ev = self.run_cli("list")
        self.assertEqual(ev[0]["runs"], [])
        self.assertFalse(os.path.exists(self.log))
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--bin", f"codex={FAKE}",
                              "--cleanup", "auto", "--keep-days", "0")
        self.assertEqual(rc, 2)
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--bin", f"codex={FAKE}",
                              "--timeout-minutes", "0")
        self.assertEqual(rc, 2)

    def test_sigterm_ends_with_final_interrupted(self):
        e = dict(self.env, FAKE_CODEX_MODE="timeout")
        p = subprocess.Popen([sys.executable, CLI, "send", "--project", self.project, "--request-file", self.req],
                             stdout=subprocess.PIPE, text=True, env=e)
        first = p.stdout.readline()
        self.assertIn('"accepted"', first)
        time.sleep(0.5)
        p.send_signal(signal.SIGTERM)
        rest = p.stdout.read().strip().splitlines()
        p.stdout.close()
        p.wait(timeout=30)
        last = json.loads(rest[-1])
        self.assertEqual(last["event"], "final")
        self.assertEqual(last["status"], "interrupted")
        self.assertEqual(p.returncode, 143)

    def test_legacy_path_prepend_config(self):
        cfg_path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["codex"].pop("node_bin", None)
        cfg["workers"]["codex"]["path_prepend"] = [os.path.join(self.tmp, "gone")]
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("旧版配置", " ".join(ev[0]["problems"]))

    def test_reader_error_is_reported(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        from agent_bridge.adapters.base import RoundRequest
        from agent_bridge.adapters.codex import CodexAdapter

        def boom(_sid):
            raise OSError("disk full")

        d = self.tmp
        req = RoundRequest(prompt="x", project_dir=self.project, schema_path="/s", reply_tmp=f"{d}/r.json",
                           stdout_path=f"{d}/o", stderr_path=f"{d}/e", timeout_s=30, on_session_id=boom)
        old = os.environ.get("FAKE_CODEX_MODE")
        os.environ["FAKE_CODEX_MODE"] = "ok"
        try:
            res = CodexAdapter({"bin": FAKE}).run_round(req)
        finally:
            if old is None:
                os.environ.pop("FAKE_CODEX_MODE", None)
        self.assertIn("disk full", res.error)
        self.assertFalse(res.completed)

    def test_round_lock(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        lock = os.path.join(self.data, "runs", run_id, ".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req)
            self.assertEqual(rc, 2)
            self.assertEqual(ev[0]["code"], "busy")
        finally:
            os.close(fd)

    def test_clean_keeps_records_and_resume_still_works(self):
        att = self.write("notes.md", "# 附件")
        rc, ev = self.send("--attach", att)
        run_id = ev[-1]["run_id"]
        run_dir = os.path.join(self.data, "runs", run_id)
        self.assertTrue(os.path.isdir(os.path.join(run_dir, "inputs")))
        rc, ev = self.run_cli("clean", "--run", run_id)
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(run_dir, "inputs")))
        self.assertTrue(os.path.exists(os.path.join(run_dir, "rounds", "01", "reply.json")))
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req)
        self.assertEqual(rc, 0, ev)
        self.assertIn("附件副本已被清理", self.calls()[-1]["stdin"])

    def test_unreadable_attachment_blocks_dispatch(self):
        att = self.write("secret.md", "x")
        os.chmod(att, 0)
        try:
            rc, ev = self.send("--attach", att)
        finally:
            os.chmod(att, 0o600)
        self.assertEqual(rc, 2)
        self.assertEqual(ev[0]["code"], "attachment_unreadable")
        self.assertFalse(os.path.exists(self.log))  # 没有派发

    @unittest.skipUnless(os.access(PANDOC, os.X_OK), "需要 pandoc")
    def test_docx_attachment_converted(self):
        md = self.write("src.md", "# 大纲\n\n- 第一点\n- 第二点\n")
        docx = os.path.join(self.tmp, "大纲.docx")
        subprocess.run([PANDOC, md, "-o", docx], check=True)
        rc, ev = self.send("--attach", docx)
        self.assertEqual(rc, 0, ev)
        with open(os.path.join(self.data, "runs", ev[-1]["run_id"], "meta.json"), encoding="utf-8") as fh:
            copy = json.load(fh)["attachments"][0]["copy"]
        with open(copy, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("agent-bridge 附件副本", text)
        self.assertIn("第一点", text)
        self.assertIn(copy, self.calls()[0]["stdin"])


if __name__ == "__main__":
    unittest.main()
