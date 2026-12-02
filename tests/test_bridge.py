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
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "scripts", "agent-bridge")
FAKE = os.path.join(ROOT, "tests", "fake_codex.py")
PANDOC = shutil.which("pandoc") or os.path.expanduser("~/.local/bin/pandoc")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from agent_bridge.errors import BridgeError  # noqa: E402


class Bridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-test-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.log = os.path.join(self.tmp, "codex.log")
        self.env = dict(os.environ, AGENT_BRIDGE_CONFIG=os.path.join(self.tmp, "cfg", "config.json"),
                        FAKE_CODEX_LOG=self.log, FAKE_CODEX_MODE="ok")
        self.env.pop("AGENT_BRIDGE_HOME", None)
        for k in ("AGENT_BRIDGE_HOST", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "FAKE_SANDBOX_MODE"):
            self.env.pop(k, None)   # 测试不受外层主窗口（例如在 Codex 里跑测试）的标记影响
        self.env["AGENT_BRIDGE_SANDBOX_EXEC"] = os.path.join(ROOT, "tests", "fake_sandbox_exec.py")
        self.env["AGENT_BRIDGE_TESTING"] = "1"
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
        return self.run_cli("send", "--level", "review", "--project", self.project, "--request-file", self.req,
                            "--host-session", session, *extra, mode=mode)

    def calls(self):
        """执行方的 exec 调用（不含派发前的 `mcp list` 查询）。"""
        with open(self.log, encoding="utf-8") as fh:
            return [c for c in map(json.loads, fh) if not c.get("mcp_list")]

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

    def test_codex_review_isolation_every_round(self):
        """0.6.0 V0.2：只读审核每轮都在 resume 前面显式关掉网页搜索、插件、apps、hooks、skill 清单、notify，
        忽略 .rules 放行规则，并在项目目录里读出生效的 MCP、全部禁用后复查。"""
        from agent_bridge.adapters.codex import ISOLATION_OFF
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["isolation"]["web_search"], "disabled")
        self.assertEqual(ev[0]["isolation"]["mcp_servers_disabled"], ["node_repl", "computer-use"])
        run_id = ev[-1]["run_id"]
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1")
        self.assertEqual(rc, 0, ev)
        with open(self.log, encoding="utf-8") as fh:
            every = [json.loads(line) for line in fh]
        listing = [c for c in every if c.get("mcp_list")]
        self.assertEqual(len(listing), 4)                                   # 每轮读一次、关掉后复查一次
        self.assertTrue(all(c["cwd"] == os.path.realpath(self.project) for c in listing))   # 项目层配置也算
        self.assertTrue(all("--ignore-rules" not in c["argv"] for c in listing))           # mcp list 不认这个参数
        for argv in (c["argv"] for c in self.calls()):
            end = argv.index("resume") if "resume" in argv else len(argv)
            head = argv[:end]
            self.assertEqual(head[head.index("-s") + 1], "read-only")
            self.assertIn("--ignore-rules", head)
            for flag in ISOLATION_OFF + ("mcp_servers={node_repl={enabled=false},computer-use={enabled=false}}",):
                self.assertIn(flag, head)
                self.assertEqual(head[head.index(flag) - 1], "-c")
        self.assertIn('web_search="disabled"', ISOLATION_OFF)

    def test_codex_review_refuses_when_mcp_cannot_be_disabled(self):
        rc, ev = self.run_cli("send", "--level", "review", "--project", self.project, "--request-file", self.req, "--host-session", "s1",
                              env={"FAKE_CODEX_MCP_STUCK": "1"})
        self.assertEqual(rc, 2, ev)
        self.assertEqual((ev[-1]["code"], ev[-1]["servers"]), ("review_isolation_unavailable", ["node_repl", "computer-use"]))
        self.assertEqual(self.calls(), [])                                   # 没有启动执行方
        self.assertFalse([e for e in ev if e.get("event") == "accepted"])     # accepted 之前就拒绝

    def test_codex_review_resume_precheck_failure_refuses_before_accepted(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1",
                              env={"FAKE_CODEX_MCP_STUCK": "1"})
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "review_isolation_unavailable")
        self.assertFalse([e for e in ev if e.get("event") == "accepted"])
        self.assertEqual(len(self.calls()), 1)                               # 续接轮没有启动执行方

    def test_codex_review_without_mcp_servers_still_isolates(self):
        """没有 MCP 服务器时只查一次、不带 mcp_servers 覆盖，其余关闭参数照传。"""
        from agent_bridge.adapters.codex import ISOLATION_OFF
        rc, ev = self.run_cli("send", "--level", "review", "--project", self.project, "--request-file", self.req, "--host-session", "s1",
                              env={"FAKE_CODEX_MCP": ""})
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["isolation"]["mcp_servers_disabled"], [])
        with open(self.log, encoding="utf-8") as fh:
            self.assertEqual(sum(1 for c in map(json.loads, fh) if c.get("mcp_list")), 1)
        argv = self.calls()[0]["argv"]
        self.assertFalse([a for a in argv if a.startswith("mcp_servers=")])
        for flag in ISOLATION_OFF:
            self.assertIn(flag, argv)

    def test_codex_review_refuses_with_managed_config(self):
        from agent_bridge.adapters import codex as codex_mod
        managed = os.path.join(self.tmp, "requirements.toml")
        with open(managed, "w", encoding="utf-8") as fh:
            fh.write("allowed_web_search_modes = [\"live\"]\n")
        with mock.patch.dict(codex_mod.MANAGED_PATHS, {sys.platform: [managed]}):
            with self.assertRaises(BridgeError) as cm:
                codex_mod.CodexAdapter({"bin": FAKE}).prepare_review(self.project)
        self.assertEqual((cm.exception.code, cm.exception.details["managed"]),
                         ("review_isolation_unavailable", [managed]))

    def test_codex_managed_config_uses_system_account_and_refuses_uncheckable(self):
        """按用户的 MDM 路径用系统账户名拼（不信 USER）；lstat 报权限错误也算“发现”，拒绝派发。"""
        import pwd
        from agent_bridge.adapters import codex as codex_mod
        real_user = pwd.getpwuid(os.getuid()).pw_name
        per_user = os.path.join(self.tmp, "{user}.plist")
        open(per_user.format(user=real_user), "w").close()
        with mock.patch.dict(codex_mod.MANAGED_PATHS, {sys.platform: [per_user]}), \
                mock.patch.dict(os.environ, {"USER": "someone-else"}):
            self.assertEqual(codex_mod.managed_config_found(), [per_user.format(user=real_user)])
        with mock.patch.dict(os.environ):
            os.environ.pop("USER", None)
            with mock.patch.dict(codex_mod.MANAGED_PATHS, {sys.platform: [per_user]}):
                self.assertEqual(codex_mod.managed_config_found(), [per_user.format(user=real_user)])
        blocked = os.path.join(self.tmp, "blocked", "requirements.toml")
        real_lstat = os.lstat

        def fake_lstat(path, *a, **k):
            if path == blocked:
                raise PermissionError(13, "Permission denied", path)
            return real_lstat(path, *a, **k)
        with mock.patch.dict(codex_mod.MANAGED_PATHS, {sys.platform: [blocked]}), \
                mock.patch.object(codex_mod.os, "lstat", fake_lstat):
            found = codex_mod.managed_config_found()
            self.assertEqual(found, [f"{blocked}（检查不了）"])
            with self.assertRaises(BridgeError) as cm:
                codex_mod.CodexAdapter({"bin": FAKE}).prepare_review(self.project)
            self.assertEqual(cm.exception.code, "review_isolation_unavailable")

    def test_codex_isolation_receipt_separates_verified_and_requested(self):
        rc, ev = self.send()
        iso = ev[0]["isolation"]
        self.assertEqual(iso["verified"], ["mcp_servers", "no_managed_config"])
        self.assertIn("web_search", iso["requested"])
        self.assertEqual(iso["telemetry"], "disabled")

    def test_test_review_template_only_in_testing_mode(self):
        """验收探针用的开场白替换：只在 AGENT_BRIDGE_TESTING=1 时生效，只换文字，隔离参数照旧。"""
        from agent_bridge.adapters.codex import ISOLATION_OFF
        tpl = os.path.join(self.tmp, "probe-preamble.md")
        with open(tpl, "w", encoding="utf-8") as fh:
            fh.write("PROBE-PREAMBLE {{worker}}\n{{request}}\n")
        rc, ev = self.run_cli("send", "--level", "review", "--project", self.project, "--request-file", self.req, "--host-session", "s1",
                              env={"AGENT_BRIDGE_TEST_REVIEW_TEMPLATE": tpl})
        self.assertEqual(rc, 0, ev)
        self.assertTrue(ev[0]["test_template"])
        with open(os.path.join(ev[0]["run_dir"], "rounds", "01", "prompt.md"), encoding="utf-8") as fh:
            self.assertTrue(fh.read().startswith("PROBE-PREAMBLE codex"))
        for flag in ISOLATION_OFF:
            self.assertIn(flag, self.calls()[0]["argv"])
        rc, ev = self.run_cli("send", "--level", "review", "--new", "--project", self.project, "--request-file", self.req,
                              "--host-session", "s2",
                              env={"AGENT_BRIDGE_TEST_REVIEW_TEMPLATE": tpl, "AGENT_BRIDGE_TESTING": "0"})
        self.assertEqual(rc, 0, ev)
        self.assertNotIn("test_template", ev[0])
        with open(os.path.join(ev[0]["run_dir"], "rounds", "01", "prompt.md"), encoding="utf-8") as fh:
            self.assertNotIn("PROBE-PREAMBLE", fh.read())
        # 临时目录以外的文件不认（正式环境误继承变量时也不生效）
        outside_tmp = os.path.join(self.project, "probe-preamble.md")
        shutil.copy(tpl, outside_tmp)
        with mock.patch.object(tempfile, "gettempdir", return_value=os.path.join(self.tmp, "elsewhere")), \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_TESTING": "1", "AGENT_BRIDGE_TEST_REVIEW_TEMPLATE": tpl}):
            from agent_bridge import core
            self.assertIsNone(core._test_review_template())
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_TESTING": "1", "AGENT_BRIDGE_TEST_REVIEW_TEMPLATE": tpl}):
            self.assertEqual(core._test_review_template(), os.path.realpath(tpl))

    def test_success_receipt_has_no_error_fields(self):
        rc, ev = self.send()
        self.assertNotIn("error", ev[-1])
        self.assertNotIn("evidence", ev[-1])

    def test_legacy_binding_still_blocks_and_migrates(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        path = os.path.join(self.data, "sessions.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["bindings"] = {"claude:s1": {"run_id": run_id, "bound": "x"}}  # 0.1.0 的旧格式
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        rc, ev = self.send()
        self.assertEqual(rc, 3)
        self.assertEqual(ev[0]["code"], "binding_exists")
        self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1")
        rc, ev = self.run_cli("find", "--host-session", "s1")
        self.assertEqual(len(ev[0]["runs"]), 1)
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

    def test_unlaunchable_binary_rejected_before_dispatch(self):
        """启动不了的可执行文件：0.4.0 起在派发前的版本探测就拦下（以前是 accepted 之后报 launch_failed）。"""
        bad = os.path.join(self.tmp, "not-a-binary")
        os.makedirs(bad)  # 目录可“执行”但无法启动
        cfg_path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["codex"]["bin"] = bad
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.send()
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "version_probe_failed")
        rc, ev = self.run_cli("list")
        self.assertEqual(ev[0]["runs"], [])   # 没有派发，不留 run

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
        rc, ev = self.run_cli("send", "--level", "review", "--project", self.project, "--request-file", self.req,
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
        p = subprocess.Popen([sys.executable, CLI, "send", "--level", "review", "--project", self.project, "--request-file", self.req],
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
            adapter = CodexAdapter({"bin": FAKE})
            adapter.prepare_review(self.project)
            res = adapter.run_round(req)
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

    def test_codex_odd_server_names_are_quoted(self):
        """MCP 服务器名作 TOML 键：带点的名字加引号（点路径会指错），裸键能表示的不加。"""
        from agent_bridge.adapters.base import RoundRequest
        from agent_bridge.adapters.codex import CodexAdapter
        with mock.patch.dict(os.environ, dict(self.env, FAKE_CODEX_MCP="a.b,plain"), clear=True):
            adapter = CodexAdapter({"adapter": "codex", "bin": FAKE})
            adapter.prepare_review(self.project)
        cmd = adapter.build_cmd(RoundRequest(prompt="", project_dir=self.project, schema_path="s", reply_tmp="r",
                                             stdout_path="o", stderr_path="e", timeout_s=1))
        self.assertIn('mcp_servers={"a.b"={enabled=false},plain={enabled=false}}', cmd)


if __name__ == "__main__":
    unittest.main()
