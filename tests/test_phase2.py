"""第二期端到端测试：终止状态、清理记录、release、目录锁、输出上限（走 CLI，用 fake_script.py 当执行方）。

运行：python3 -m unittest tests.test_phase2 -v
"""

import contextlib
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
FAKE = os.path.join(ROOT, "tests", "fake_script.py")
REPLY = {"verdict": "approve", "summary": "ok", "issues": [], "questions": []}


def j(obj):
    return json.dumps(obj, ensure_ascii=False)


CODEX_OK = {"lines": [j({"type": "thread.started", "thread_id": "{SID}"}), j({"type": "turn.completed"})],
            "reply": j(REPLY)}


class Phase2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-p2-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.pidfile = os.path.join(self.tmp, "child.pid")
        os.chmod(FAKE, os.stat(FAKE).st_mode | stat.S_IXUSR)
        self.env = dict(os.environ, AGENT_BRIDGE_CONFIG=os.path.join(self.tmp, "cfg", "config.json"),
                        AGENT_BRIDGE_TESTING="1", FAKE_SCRIPT_CHILD=self.pidfile,
                        FAKE_SCRIPT_VERSION="0.172.0",
                        FAKE_SCRIPT_LOG=os.path.join(self.tmp, "calls.log"),
                        AGENT_BRIDGE_SANDBOX_EXEC=os.path.join(ROOT, "tests", "fake_sandbox_exec.py"))
        for k in ("AGENT_BRIDGE_HOME", "AGENT_BRIDGE_HOST", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
                  "FAKE_SANDBOX_MODE", "AGENT_BRIDGE_TEST_LIMITS", "FAKE_SCRIPT_FORCE_SID"):
            self.env.pop(k, None)
        rc, out = self.cli("setup", "--non-interactive", "--workers", "codex,cx2", "--bin", f"codex={FAKE}",
                           "--bin", f"cx2={FAKE}", "--adapter", "cx2=codex", "--default-worker", "codex",
                           "--data-dir", "data", "--recent-hours", "0")
        self.assertEqual(rc, 0, out)
        self.data = os.path.join(self.tmp, "cfg", "data")
        self.req = os.path.join(self.tmp, "req.md")
        with open(self.req, "w", encoding="utf-8") as fh:
            fh.write("# 测试\n\n内容")
        self.script(CODEX_OK)

    def tearDown(self):
        if os.path.exists(self.pidfile):
            with open(self.pidfile) as fh:
                pid = int(fh.read() or 0)
            if pid:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def script(self, script):
        path = os.path.join(self.tmp, f"script-{time.monotonic_ns()}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(script, fh, ensure_ascii=False)
        self.env["FAKE_SCRIPT"] = path

    def cli(self, *args, env=None, timeout=90):
        e = dict(self.env, **(env or {}))
        p = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=e,
                           timeout=timeout)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        return p.returncode, events or p.stdout + p.stderr

    def send(self, *extra, session="s1", env=None):
        return self.cli("send", "--level", "review", "--host", "claude", "--project", self.project, "--request-file", self.req,
                        "--host-session", session, *extra, env=env)

    def resume(self, run_id, session="s1"):
        return self.cli("resume", "--host", "claude", "--run", run_id, "--request-file", self.req,
                        "--host-session", session)

    def meta(self, run_id):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def calls(self):
        path = self.env["FAKE_SCRIPT_LOG"]
        if not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as fh:
            return len(fh.readlines())

    def child(self):
        with open(self.pidfile) as fh:
            return int(fh.read())

    def kill_child(self):
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.child(), signal.SIGKILL)
        time.sleep(0.3)

    # ------------------------------------------------------------------

    def test_normal_round_records_cleanup_and_no_marker(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        final = ev[-1]
        self.assertEqual(final["stop_reason"], "completed")
        self.assertIn(final["cleanup"]["state"], ("gone", "zombies_only"))
        self.assertNotIn("cleanup_pending", final)
        rnd = self.meta(final["run_id"])["rounds"][0]
        self.assertNotIn("cleanup_pending", rnd)
        self.assertEqual(rnd["stop_reason"], "completed")

    def test_escaped_process_blocks_resume_until_release(self):
        self.script(dict(CODEX_OK, child={"setsid": True}))
        rc, ev = self.send()
        self.assertEqual(rc, 1, ev)
        final = ev[-1]
        self.assertEqual(final["error"]["code"], "reader_failed")   # 管道没读完
        self.assertEqual(final["cleanup"]["state"], "unverified")
        marker = final["cleanup_pending"]["id"]
        run_id = final["run_id"]
        self.assertEqual(self.meta(run_id)["rounds"][0]["cleanup_pending"]["auto_release"], False)
        rc, ev = self.cli("list")
        self.assertEqual(ev[0]["runs"][0]["cleanup_pending"], [marker])

        self.script(CODEX_OK)
        before = self.calls()
        rc, ev = self.resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        self.assertEqual(ev[-1]["markers"][0]["marker"], marker)
        self.assertFalse(ev[-1]["markers"][0]["auto_release"])
        self.assertEqual(self.calls(), before)                      # 执行方没被启动
        self.assertEqual(len(self.meta(run_id)["rounds"]), 1)       # 没建新轮

        # 即使逃出去的进程已经结束，进程组号也证明不了什么：仍要用户 release
        self.kill_child()
        rc, ev = self.resume(run_id)
        self.assertEqual(rc, 3, ev)

        rc, ev = self.cli("release", "--run", run_id, "--marker", "deadbeef")
        self.assertEqual((rc, ev[-1]["code"]), (2, "marker_not_found"))
        rc, ev = self.cli("release", "--run", run_id, "--marker", marker)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["event"], "released")
        rc, ev = self.cli("release", "--run", run_id, "--marker", marker)
        self.assertTrue(ev[-1].get("already"))
        rc, ev = self.resume(run_id)
        self.assertEqual(rc, 0, ev)
        rounds = self.meta(run_id)["rounds"]
        self.assertEqual(rounds[0]["cleanup_released"]["by"], "user")
        self.assertEqual(len(rounds), 2)

    def test_completed_but_unverified_is_termination_unverified(self):
        """回复合法、但进程组停不干净（这里用 patch 模拟）→ termination_unverified，不发布回复。"""
        # 用一个回复合法、但留下逃逸进程且管道已关闭的脚本：逃逸进程不占管道，进程组本身也没了
        # —— 运行器认为干净。所以直接在进程内调用 core，patch 运行器的 group_state。
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        from unittest import mock
        from agent_bridge import cli
        from agent_bridge.adapters import runner
        env_backup = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        out = []
        try:
            with mock.patch.object(runner, "group_state", return_value="alive"), \
                    mock.patch.object(runner, "stop_group",
                                      return_value={"state": "alive", "pgid": 1, "signals": ["TERM", "KILL"]}), \
                    mock.patch("agent_bridge.core.emit", side_effect=out.append):
                rc = cli.main(["send", "--level", "review", "--host", "claude", "--project", self.project, "--request-file", self.req,
                               "--host-session", "s1"])
        finally:
            os.environ.clear()
            os.environ.update(env_backup)
        final = out[-1]
        self.assertEqual(rc, 1)
        self.assertEqual(final["error"]["code"], "termination_unverified")
        self.assertNotIn("reply_md", final)
        self.assertEqual(final["cleanup_pending"]["state"], "alive")
        rnd = self.meta(final["run_id"])["rounds"][0]
        self.assertFalse(os.path.exists(os.path.join(self.data, "runs", final["run_id"], "rounds", "01",
                                                     "reply.json")))
        self.assertIn("cleanup_pending", rnd)

    def _plant_marker(self, run_id, pgid):
        path = os.path.join(self.data, "runs", run_id, "meta.json")
        meta = self.meta(run_id)
        meta["rounds"][-1]["cleanup_pending"] = {"id": "abcd1234", "round": 1, "pgid": pgid,
                                                 "leader_pid": pgid, "leader_started": None, "since": "x"}
        meta["rounds"][-1]["status"] = "running"
        meta["status"] = "running"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)

    def test_crash_with_live_group_blocks_then_auto_releases(self):
        """桥接进程崩溃后留下的记录：组里还有活进程 → 拒绝；组没了 → 自动解除、照常续接。"""
        att = os.path.join(self.tmp, "a.md")
        with open(att, "w", encoding="utf-8") as fh:
            fh.write("附件")
        rc, ev = self.send("--attach", att)   # 有附件副本，clean 才会考虑这个 run
        run_id = ev[-1]["run_id"]
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            self._plant_marker(run_id, live.pid)
            rc, ev = self.resume(run_id)
            self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
            self.assertTrue(ev[-1]["markers"][0]["auto_release"])
            rc, ev = self.cli("clean", "--run", run_id)
            self.assertIn({"run_id": run_id, "reason": "cleanup_pending"}, ev[-1]["skipped"])
        finally:
            live.kill()
            live.wait()
        rc, ev = self.resume(run_id)
        self.assertEqual(rc, 0, ev)
        rounds = self.meta(run_id)["rounds"]
        self.assertEqual(rounds[0]["cleanup_released"]["by"], "auto")
        self.assertEqual(rounds[0]["status"], "interrupted")   # 崩溃的那一轮：解除后按中断记，不重发

    def test_crash_without_pgid_needs_user(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        self._plant_marker(run_id, None)
        rc, ev = self.resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"))
        self.assertFalse(ev[-1]["markers"][0]["auto_release"])

    def test_output_limit_exceeded(self):
        self.script(dict(CODEX_OK, flood={"stream": "stderr", "bytes": 300000}, hang=30))
        rc, ev = self.send(env={"AGENT_BRIDGE_TEST_LIMITS": "1000000,100000,1000000"})
        self.assertEqual(rc, 1, ev)
        final = ev[-1]
        self.assertEqual(final["error"]["code"], "output_limit_exceeded")
        self.assertEqual(final["error"]["stream"], "stderr")
        self.assertEqual(final["stop_reason"], "output_limit_exceeded")
        self.assertNotIn("cleanup_pending", final)

    def test_reply_too_large(self):
        big = dict(REPLY, summary="x" * (2 << 20))
        self.script(dict(CODEX_OK, reply=j(big)))
        rc, ev = self.send()
        self.assertEqual((rc, ev[-1]["error"]["code"]), (1, "reply_too_large"))

    @staticmethod
    def _reap(p):
        """测试自己开的 Popen 由测试负责收尾：进程还在就杀掉并回收，再关闭 stdout 管道。"""
        if p.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=30)
        if p.stdout is not None:
            p.stdout.close()

    def test_sigterm_records_cleanup(self):
        self.script(dict(CODEX_OK, lines=CODEX_OK["lines"][:1], hang=60))
        p = subprocess.Popen([sys.executable, CLI, "send", "--level", "review", "--host", "claude", "--project", self.project,
                              "--request-file", self.req, "--host-session", "s1"],
                             stdout=subprocess.PIPE, text=True, env=self.env)
        try:                                     # 断言失败也要停掉 CLI、关闭 stdout 管道（在 tearDown 删目录之前）
            self.assertIn('"accepted"', p.stdout.readline())
            time.sleep(0.8)
            p.send_signal(signal.SIGTERM)
            rest = p.stdout.read().strip().splitlines()
            p.wait(timeout=60)
        finally:
            self._reap(p)
        final = json.loads(rest[-1])
        self.assertEqual((final["status"], p.returncode), ("interrupted", 143))
        self.assertEqual(final["stop_reason"], "signal")
        self.assertIn(final["cleanup"]["state"], ("gone", "zombies_only"))
        self.assertNotIn("cleanup_pending", self.meta(final["run_id"])["rounds"][0])

    def test_sigterm_during_spawn_registration_clears_marker(self):
        """在补写进程信息（on_spawn）时被中断：仍发 interrupted 的 final，确认进程组已停后清除清理记录。"""
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        from unittest import mock
        from agent_bridge import cli, core
        real_save = core.mailbox.save_meta

        def save(run_dir, meta):
            marker = (meta["rounds"][-1] if meta.get("rounds") else {}).get("cleanup_pending") or {}
            if marker.get("pgid") and not getattr(save, "fired", False):
                save.fired = True
                raise KeyboardInterrupt          # 模拟 SIGTERM 落在补写进程信息这一步
            return real_save(run_dir, meta)

        self.script(dict(CODEX_OK, lines=CODEX_OK["lines"][:1], hang=60))
        env_backup = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        out = []
        start = time.monotonic()
        try:
            with mock.patch.object(core.mailbox, "save_meta", side_effect=save), \
                    mock.patch("agent_bridge.core.emit", side_effect=out.append):
                with self.assertRaises(SystemExit) as cm:
                    cli.main(["send", "--level", "review", "--host", "claude", "--project", self.project, "--request-file", self.req,
                              "--host-session", "s1"])
        finally:
            os.environ.clear()
            os.environ.update(env_backup)
        self.assertLess(time.monotonic() - start, 20)
        self.assertEqual(cm.exception.code, 130)
        final = out[-1]
        self.assertEqual((final["status"], final["stop_reason"]), ("interrupted", "signal"))
        self.assertIn(final["cleanup"]["state"], ("gone", "zombies_only"))
        self.assertNotIn("cleanup_pending", final)
        self.assertNotIn("cleanup_pending", self.meta(final["run_id"])["rounds"][0])

    # --- agent 身份（第 6 步）---

    def edit_config(self, fn):
        path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        fn(cfg)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)

    def edit_meta(self, run_id, fn):
        path = os.path.join(self.data, "runs", run_id, "meta.json")
        meta = self.meta(run_id)
        fn(meta)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)

    def test_setup_writes_canonical_agent(self):
        with open(self.env["AGENT_BRIDGE_CONFIG"], encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["workers"]["codex"]["agent"], "codex")
        self.assertEqual(cfg["workers"]["cx2"]["agent"], "codex")

    def test_unknown_host_falls_back_to_adapter_name(self):
        """未知主窗口按旧规则（主窗口名 == adapter 名）判断：--host dsh 派 dsh 仍被拒。"""
        rc, ev = self.cli("setup", "--non-interactive", "--force", "--workers", "dsh", "--bin", f"dsh={FAKE}")
        self.assertEqual(rc, 0, ev)
        rc, ev = self.cli("send", "--level", "review", "--host", "dsh", "--worker", "dsh", "--project", self.project,
                          "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "self_dispatch"), ev)

    def test_known_host_compares_agent(self):
        rc, ev = self.cli("send", "--level", "review", "--host", "codex", "--worker", "codex", "--project", self.project,
                          "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "self_dispatch"))
        self.assertEqual(ev[-1]["agent"], "codex")

    def test_config_agent_must_match_adapter(self):
        self.edit_config(lambda c: c["workers"]["cx2"].update(agent="claude"))
        rc, ev = self.cli("send", "--level", "review", "--host", "claude", "--worker", "cx2", "--project", self.project,
                          "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_config"), ev)   # 不能靠改配置绕过“不派给自己”
        # setup 也校验没列出的已有执行方
        rc, ev = self.cli("setup", "--non-interactive", "--force", "--workers", "codex")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_config"), ev)

    def test_legacy_config_without_agent_still_works(self):
        self.edit_config(lambda c: [w.pop("agent", None) for w in c["workers"].values()])
        rc, ev = self.cli("send", "--level", "review", "--host", "codex", "--worker", "codex", "--project", self.project,
                          "--request-file", self.req, "--host-session", "s1")
        self.assertEqual(ev[-1]["code"], "self_dispatch")   # 按 adapter 推断
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        with open(self.env["AGENT_BRIDGE_CONFIG"], encoding="utf-8") as fh:
            self.assertNotIn("agent", json.load(fh)["workers"]["codex"])   # 不回写

    def test_old_run_without_agent_resumes_and_is_not_backfilled(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        self.edit_meta(run_id, lambda m: m.pop("agent"))
        rc, ev = self.resume(run_id)
        self.assertEqual(rc, 0, ev)
        self.assertNotIn("agent", self.meta(run_id))

    def test_run_agent_change_is_worker_changed(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        self.edit_meta(run_id, lambda m: m.update(agent="somethingelse"))
        before = self.calls()
        rc, ev = self.resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (2, "worker_changed"), ev)
        self.assertEqual((ev[-1]["run_agent"], ev[-1]["current_agent"]), ("somethingelse", "codex"))
        self.assertEqual(self.calls(), before)


if __name__ == "__main__":
    unittest.main()
