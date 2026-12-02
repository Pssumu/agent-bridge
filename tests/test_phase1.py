"""第一期修复的测试：漏传 --host、数据目录不可写、嵌套沙箱、跨主窗口续接的报错顺序、结构化绑定。

全部用假 CLI，不消耗额度。运行：python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import contextlib
import io
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "scripts", "agent-bridge")
FAKE_CODEX = os.path.join(ROOT, "tests", "fake_codex.py")
FAKE_CLAUDE = os.path.join(ROOT, "tests", "fake_claude.py")
FAKE_SANDBOX = os.path.join(ROOT, "tests", "fake_sandbox_exec.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge import cli, core  # noqa: E402
from agent_bridge.adapters import codex as codex_adapter  # noqa: E402
from agent_bridge.errors import BridgeError, StorageError  # noqa: E402
from agent_bridge.hosts import resolve_host, valid_name  # noqa: E402
from agent_bridge.sessions import SessionStore, bindings_for, host_key  # noqa: E402

TASKS = ("review", "implement")
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


class Phase1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-p1-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.codex_log = os.path.join(self.tmp, "codex.log")
        self.claude_log = os.path.join(self.tmp, "claude.log")
        self.cfg_path = os.path.join(self.tmp, "cfg", "config.json")
        self.env = dict(os.environ, AGENT_BRIDGE_CONFIG=self.cfg_path, FAKE_CODEX_LOG=self.codex_log,
                        FAKE_CLAUDE_LOG=self.claude_log, FAKE_CODEX_MODE="ok", FAKE_CLAUDE_MODE="ok",
                        AGENT_BRIDGE_SANDBOX_EXEC=FAKE_SANDBOX, AGENT_BRIDGE_TESTING="1")
        for k in ("AGENT_BRIDGE_HOME", "AGENT_BRIDGE_HOST", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
                  "FAKE_SANDBOX_MODE", "FAKE_CLAUDE_VERSION"):
            self.env.pop(k, None)
        for f in (FAKE_CODEX, FAKE_CLAUDE, FAKE_SANDBOX):
            os.chmod(f, os.stat(f).st_mode | stat.S_IXUSR)
        rc, out = self.run_cli(
            "setup", "--non-interactive", "--main-agents", "claude,codex", "--workers", "codex,claude",
            "--bin", f"codex={FAKE_CODEX}", "--bin", f"claude={FAKE_CLAUDE}",
            "--model", "codex=gpt-test", "--model", "claude=sonnet",
            "--default-worker", "codex", "--data-dir", "data", "--recent-hours", "0")
        self.assertEqual(rc, 0, out)
        self.data = os.path.join(self.tmp, "cfg", "data")
        self.req = self.write("req.md", "# 请审核\n\n内容")
        self._locked = []

    def tearDown(self):
        for path in self._locked:
            if os.path.exists(path):
                os.chmod(path, 0o700)
        for dirpath, dirnames, _ in os.walk(self.tmp):   # 假 codex 可能把轮次目录改成只读
            for d in dirnames:
                try:
                    os.chmod(os.path.join(dirpath, d), 0o700)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def run_cli(self, *args, env=None):
        e = dict(self.env, **(env or {}))
        p = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=e, timeout=60)
        self.assertNotIn("Traceback", p.stderr, p.stderr)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        return p.returncode, events or p.stdout + p.stderr

    def send(self, *extra, host="claude", session="s1", env=None):
        host_args = ["--host", host] if host else []
        return self.run_cli("send", "--level", "review", *host_args, "--host-session", session, "--project", self.project,
                            "--request-file", self.req, *extra, env=env)

    def calls(self, log):
        if not os.path.exists(log):
            return []
        with open(log, encoding="utf-8") as fh:
            return [c for c in map(json.loads, fh) if not c.get("mcp_list")]   # 不含派发前的 `mcp list` 查询

    def sessions(self):
        path = os.path.join(self.data, "sessions.json")
        if not os.path.exists(path):
            return {"bindings": {}}
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def runs(self):
        root = os.path.join(self.data, "runs")
        return sorted(os.listdir(root)) if os.path.isdir(root) else []

    def run_inproc(self, *argv, env=None, patches=()):
        """在本进程里跑 CLI，便于注入故障（mock）。返回 (退出码, 事件列表)。"""
        buf = io.StringIO()
        with mock.patch.dict(os.environ, dict(self.env, **(env or {})), clear=True), \
                contextlib.ExitStack() as stack, contextlib.redirect_stdout(buf):
            for target, kwargs in patches:
                stack.enter_context(mock.patch(target, **kwargs))
            rc = cli.main(list(argv))
        return rc, [json.loads(line) for line in buf.getvalue().splitlines() if line.startswith("{")]

    def meta(self, run_id):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def lock_readonly(self, path):
        os.chmod(path, 0o500)
        self._locked.append(path)

    # ---------------------------------------------------------------- #1 漏传 --host

    def test_missing_host_with_codex_marker_is_rejected_before_anything(self):
        for marker in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
            rc, ev = self.send(host=None, env={marker: "t-1", "CLAUDECODE": "1"})
            self.assertEqual(rc, 2, ev)
            self.assertEqual(ev[-1]["code"], "host_required")
            self.assertEqual(ev[-1]["detected"], ["codex"])
            self.assertEqual(ev[-1]["markers"], [marker])
        self.assertEqual(self.calls(self.codex_log), [])
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.sessions()["bindings"], {})
        rc, ev = self.run_cli("find", "--host-session", "s1", env={"CODEX_THREAD_ID": "t-1"})
        self.assertEqual((rc, ev[-1]["code"]), (2, "host_required"))

    def test_explicit_host_wins_over_markers(self):
        env = {"CODEX_THREAD_ID": "t-1", "CLAUDECODE": "1"}
        rc, ev = self.send("--worker", "claude", host="codex", env=env)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["warnings"], [])
        rc, ev = self.send(host=None, session="s2", env=dict(env, AGENT_BRIDGE_HOST="codex"))
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["worker"], "claude")   # codex 主窗口的默认执行方

    def test_no_markers_defaults_to_claude_with_warning(self):
        rc, ev = self.send(host=None, env={})
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["worker"], "codex")
        self.assertTrue(any("--host" in w for w in ev[0]["warnings"]))
        rc, ev = self.run_cli("find", "--host-session", "s1")
        self.assertEqual(rc, 0, ev)
        self.assertTrue(ev[-1]["warnings"])

    def test_resolve_host_unit(self):
        self.assertEqual(resolve_host("codex", env={}), ("codex", "argument"))
        self.assertEqual(resolve_host(None, env={"AGENT_BRIDGE_HOST": "codex"}), ("codex", "env"))
        self.assertEqual(resolve_host(None, env={"CLAUDECODE": "1"}), ("claude", "default"))
        self.assertEqual(resolve_host(None, env={"CODEX_THREAD_ID": ""}), ("claude", "default"))
        with self.assertRaises(BridgeError) as cm:
            resolve_host(None, env={"CODEX_THREAD_ID": "x"})
        self.assertEqual(cm.exception.code, "host_required")

    # ---------------------------------------------------------------- #7 名字校验、结构化绑定

    def test_bad_host_and_worker_names_rejected(self):
        for host in ("co:dex", "a#b", "has space"):
            rc, ev = self.send(host=host)
            self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"), host)
        rc, ev = self.send("--worker", "co#dex")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"))
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "x#y",
                              "--bin", f"x#y={FAKE_CODEX}")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"))
        self.assertEqual(self.calls(self.codex_log), [])

    def test_bindings_are_structured(self):
        rc, ev = self.send(session="abc")
        self.assertEqual(rc, 0, ev)
        value = self.sessions()["bindings"]["claude:abc#codex#review"]
        self.assertEqual({k: value[k] for k in ("run_id", "host", "session", "worker", "task")},
                         {"run_id": ev[-1]["run_id"], "host": "claude", "session": "abc",
                          "worker": "codex", "task": "review"})

    def test_session_id_with_separator_is_rejected(self):
        for sid in ("abc#def", "a b", "x\ny"):
            rc, ev = self.send(session=sid)
            self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"), sid)
            rc, ev = self.run_cli("find", "--host", "claude", "--host-session", sid)
            self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"), sid)
        self.assertEqual(self.calls(self.codex_log), [])
        self.assertEqual(host_key("claude", "${CLAUDE_SESSION_ID}"), None)   # 未替换的占位符仍视为没有
        self.assertEqual(host_key("claude", "a:b"), "claude:a:b")              # 冒号可以

    def test_name_validation_rejects_trailing_newline(self):
        self.assertFalse(valid_name("codex\n"))
        self.assertTrue(valid_name("deepseek-oc"))
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["codex\n"] = cfg["workers"]["codex"]
        cfg["default_worker"] = "codex\n"
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.send()
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"))

    def test_bindings_for_legacy_and_ambiguous_keys(self):
        bindings = {
            # 0.2 / 0.3 写的：只有键、没有字段
            "claude:abc#codex#review": {"run_id": "r1"},
            # 会话 abc#def 的旧记录：解析出 3 段，不能算会话 abc 的
            "claude:abc#def#codex#review": {"run_id": "r2"},
            # 0.1.0 旧键
            "claude:abc": {"run_id": "r0"},
            # 新记录：以字段为准
            "claude:zzz#claude#review": {"run_id": "r3", "host": "claude", "session": "abc",
                                         "worker": "claude", "task": "review"},
            # 别的主窗口
            "codex:abc#claude#review": {"run_id": "r4", "host": "codex", "session": "abc",
                                        "worker": "claude", "task": "review"},
        }
        new, legacy = bindings_for(bindings, "claude:abc", TASKS)
        self.assertEqual(new, {("codex", "review"): "r1", ("claude", "review"): "r3"})
        self.assertEqual(legacy, ["r0"])
        # 旧版允许的、带 # 的会话：按严格解析仍能找回（新版不再接受这类会话 ID 作为输入）
        new, legacy = bindings_for(bindings, "claude:abc#def", TASKS)
        self.assertEqual(new, {("codex", "review"): "r2"})

    def test_bind_records_fields_with_separators_in_session(self):
        data = {"bindings": {}}
        SessionStore.bind(data, "codex:a:b#claude#implement", "r9", "claude", "implement")
        value = data["bindings"]["codex:a:b#claude#implement"]
        self.assertEqual((value["host"], value["session"], value["task"]), ("codex", "a:b", "implement"))

    # ---------------------------------------------------------------- #2 数据目录不可写

    @unittest.skipIf(IS_ROOT, "root 不受目录权限限制")
    def test_unwritable_data_dir_is_structured_and_leaves_nothing(self):
        os.makedirs(self.data, exist_ok=True)
        self.lock_readonly(self.data)
        rc, ev = self.send()
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "data_dir_unwritable")
        self.assertIn("path", ev[-1])
        self.assertEqual(self.calls(self.codex_log), [])
        # 只读命令仍然能用
        rc, ev = self.run_cli("list")
        self.assertEqual(rc, 0, ev)
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
        self.assertEqual(rc, 0, ev)

    @unittest.skipIf(IS_ROOT, "root 不受目录权限限制")
    def test_unwritable_runs_dir_leaves_no_binding(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        # 数据目录本身可写（通过预检），但建不了新 run：绑定不能先写进去
        self.lock_readonly(os.path.join(self.data, "runs"))
        rc, ev = self.send(session="s2")
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "data_dir_unwritable")
        self.assertEqual(self.sessions()["bindings"].get("claude:s2#codex#review"), None)
        self.assertEqual(self.runs(), [run_id])

    @unittest.skipIf(IS_ROOT, "root 不受目录权限限制")
    def test_setup_checks_data_dir_before_writing_config(self):
        locked = os.path.join(self.tmp, "locked")
        os.makedirs(locked)
        self.lock_readonly(locked)
        cfg2 = os.path.join(self.tmp, "cfg2", "config.json")
        rc, ev = self.run_cli("setup", "--non-interactive", "--workers", "codex", "--bin", f"codex={FAKE_CODEX}",
                              "--data-dir", os.path.join(locked, "data"), env={"AGENT_BRIDGE_CONFIG": cfg2})
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "data_dir_unwritable")
        self.assertFalse(os.path.exists(cfg2))

    @unittest.skipIf(IS_ROOT, "root 不受目录权限限制")
    def test_storage_failure_after_accepted_still_emits_final(self):
        rc, ev = self.send(env={"FAKE_CODEX_MODE": "lock_rdir"})
        self.assertEqual(rc, 1, ev)
        self.assertEqual(ev[0]["event"], "accepted")
        self.assertEqual(ev[-1]["event"], "final")
        self.assertEqual(ev[-1]["status"], "failed")
        self.assertEqual(ev[-1]["error"]["code"], "data_dir_unwritable")
        self.assertEqual(ev[-1]["worker_status"], "completed")

    # ---------------------------------------------------------------- #3 嵌套沙箱

    def test_nested_sandbox_preflight_blocks_dispatch(self):
        rc, ev = self.send(env={"FAKE_SANDBOX_MODE": "nested_denied"})
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "sandbox_unavailable")
        self.assertEqual(ev[-1]["exit_code"], 71)
        self.assertEqual(self.calls(self.codex_log), [])
        self.assertEqual(self.runs(), [])
        rc, ev = self.run_cli("doctor", env={"FAKE_SANDBOX_MODE": "nested_denied"})
        self.assertEqual(rc, 1)
        self.assertTrue(any("sandbox_unavailable" in p for p in ev[-1]["problems"]))
        # Claude 执行方不靠 sandbox-exec，不受影响
        rc, ev = self.send("--worker", "claude", host="codex", env={"FAKE_SANDBOX_MODE": "nested_denied"})
        self.assertEqual(rc, 0, ev)

    def test_real_nested_sandbox_events_complete_with_warning(self):
        # 真实事件里没有命令事件，桥接层无法可靠判失败：照常完成，但在 final 里带提醒
        rc, ev = self.send(env={"FAKE_CODEX_MODE": "sandbox_real"})
        self.assertEqual(rc, 0, ev)
        final = ev[-1]
        self.assertEqual((final["status"], final["verdict"]), ("completed", "blocked"))
        self.assertTrue(any("sandbox_apply" in w for w in final["warnings"]))

    def test_business_blocked_has_no_warning(self):
        rc, ev = self.send(env={"FAKE_CODEX_MODE": "blocked"})
        self.assertEqual((rc, ev[-1]["status"], ev[-1]["verdict"]), (0, "completed", "blocked"))
        self.assertNotIn("warnings", ev[-1])

    def test_unexplained_preflight_failure_does_not_block(self):
        rc, ev = self.send(env={"FAKE_SANDBOX_MODE": "other_fail"})
        self.assertEqual(rc, 0, ev)
        self.assertTrue(any("sandbox_unverified" in w for w in ev[0]["warnings"]))
        rc, ev = self.send(session="s2", env={"AGENT_BRIDGE_SANDBOX_EXEC": os.path.join(self.tmp, "nope")})
        self.assertEqual(rc, 0, ev)
        self.assertTrue(any("sandbox_unverified" in w for w in ev[0]["warnings"]))
        rc, ev = self.run_cli("doctor", env={"FAKE_SANDBOX_MODE": "other_fail"})
        self.assertEqual(rc, 0, ev)
        self.assertTrue(ev[-1]["notes"])

    def test_sandbox_override_needs_testing_flag(self):
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_SANDBOX_EXEC": "/tmp/x"}, clear=True):
            self.assertEqual(codex_adapter.sandbox_exec_path(), codex_adapter.SANDBOX_EXEC)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_SANDBOX_EXEC": "/tmp/x", "AGENT_BRIDGE_TESTING": "1"},
                             clear=True):
            self.assertEqual(codex_adapter.sandbox_exec_path(), "/tmp/x")

    def test_preflight_timeout_and_oserror_are_unverified(self):
        with mock.patch.object(codex_adapter.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("x", 10)), \
                mock.patch.object(codex_adapter.sys, "platform", "darwin"), \
                mock.patch.object(codex_adapter.os.path, "exists", return_value=True):
            self.assertEqual(codex_adapter.probe_nested_sandbox()["code"], "sandbox_unverified")
        with mock.patch.object(codex_adapter.subprocess, "run", side_effect=PermissionError(13, "denied")), \
                mock.patch.object(codex_adapter.sys, "platform", "darwin"), \
                mock.patch.object(codex_adapter.os.path, "exists", return_value=True):
            pre = codex_adapter.probe_nested_sandbox()
            self.assertEqual((pre["code"], pre["blocking"]), ("sandbox_unverified", False))
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(codex_adapter.sys, "platform", "linux"):
            self.assertIsNone(codex_adapter.probe_nested_sandbox())

    def test_mentions_sandbox_failure_unit(self):
        msg = "sandbox-exec: sandbox_apply: Operation not permitted"
        hit = {"type": "item.completed", "item": {"type": "agent_message", "text": f"工具返回：{msg}"}}
        self.assertTrue(codex_adapter.mentions_sandbox_failure(hit))
        self.assertFalse(codex_adapter.mentions_sandbox_failure(
            {"item": {"type": "command_execution", "aggregated_output": msg}}))
        self.assertFalse(codex_adapter.mentions_sandbox_failure({"item": {"type": "agent_message", "text": 5}}))
        self.assertFalse(codex_adapter.mentions_sandbox_failure(None))

    # ---------------------------------------------------------------- #2 派发前回滚、派发后收尾

    def test_new_send_failing_before_dispatch_restores_old_binding(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        old = ev[-1]["run_id"]
        old_value = self.sessions()["bindings"]["claude:s1#codex#review"]
        rc, ev = self.run_inproc(
            "send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
            "--request-file", self.req, "--new",
            patches=[("agent_bridge.core.convert.prepare",
                      {"side_effect": BridgeError("attachment_unreadable", "x")})])
        self.assertEqual((rc, ev[-1]["code"]), (2, "attachment_unreadable"))
        self.assertNotIn("cleanup", ev[-1])
        self.assertEqual(self.sessions()["bindings"]["claude:s1#codex#review"], old_value)
        new = [r for r in self.runs() if r != old]
        self.assertEqual(len(new), 1)
        self.assertEqual(self.meta(new[0])["status"], "failed")
        self.assertEqual(self.meta(new[0])["error"]["code"], "not_dispatched")
        rc, ev = self.send("--new")   # 锁已释放，可以正常再开
        self.assertEqual(rc, 0, ev)

    def test_sessions_write_failure_publishes_nothing(self):
        boom = StorageError("data_dir_unwritable", "x", path="sessions.json")
        rc, ev = self.run_inproc(
            "send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
            "--request-file", self.req,
            patches=[("agent_bridge.sessions.atomic_write_json", {"side_effect": boom}),
                     ("agent_bridge.core.atomic_write_json", {"side_effect": boom})])
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_dir_unwritable"))
        self.assertEqual(self.sessions()["bindings"], {})
        self.assertEqual([self.meta(r)["status"] for r in self.runs()], ["failed"])
        self.assertEqual(self.calls(self.codex_log), [])

    @unittest.skipIf(IS_ROOT, "root 不受文件权限限制")
    def test_unreadable_reply_after_dispatch_is_final_not_usage_error(self):
        rc, ev = self.send(env={"FAKE_CODEX_MODE": "unreadable_reply"})
        self.assertEqual(rc, 1, ev)
        self.assertEqual([e["event"] for e in ev], ["accepted", "final"])
        self.assertEqual(ev[-1]["error"]["code"], "data_dir_unwritable")
        self.assertNotIn("worker_status", ev[-1])   # 回复都没读到，执行结果不确定
        self.assertTrue(ev[-1]["state_saved"])
        meta = self.meta(ev[-1]["run_id"])
        self.assertEqual((meta["status"], meta["rounds"][-1]["status"]), ("failed", "failed"))

    @unittest.skipIf(IS_ROOT, "root 不受目录权限限制")
    def test_show_does_not_trust_reply_files_without_committed_status(self):
        rc, ev = self.send(env={"FAKE_CODEX_MODE": "lock_rundir"})
        self.assertEqual(rc, 1, ev)
        final = ev[-1]
        self.assertEqual((final["status"], final["worker_status"], final["state_saved"]),
                         ("failed", "completed", False))
        run_id = final["run_id"]
        self.assertTrue(os.path.exists(os.path.join(final["evidence"], "reply.md")))
        rc, ev = self.run_cli("show", "--run", run_id)
        self.assertEqual(ev[-1]["status"], "running")
        self.assertIn("unconfirmed_reply", ev[-1])
        rc, ev = self.run_cli("show", "--run", run_id, "--json")
        self.assertIsNone(ev[-1]["reply"])

    @unittest.skipIf(IS_ROOT, "root 不受文件权限限制")
    def test_unreadable_meta_is_reported_by_find_and_list(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        meta_path = os.path.join(self.data, "runs", run_id, "meta.json")
        os.chmod(meta_path, 0)
        try:
            rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
            self.assertEqual(rc, 0, ev)
            self.assertEqual(ev[-1]["runs"][0]["error"]["code"], "data_dir_unwritable")
            rc, ev = self.run_cli("list")
            self.assertEqual(ev[-1]["unreadable"][0]["run_id"], run_id)
        finally:
            os.chmod(meta_path, 0o600)

    def test_corrupt_sessions_file_is_structured(self):
        os.makedirs(self.data, exist_ok=True)
        with open(os.path.join(self.data, "sessions.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        rc, ev = self.send()
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"))
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"))
        self.assertEqual(self.calls(self.codex_log), [])

    # ---------------------------------------------------------------- #5 跨主窗口续接的报错顺序

    def test_cross_host_resume_reports_owner_first(self):
        rc, ev = self.send()   # claude 主窗口 → codex 执行方
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        n_calls = len(self.calls(self.codex_log))
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["codex"]["bin"] = os.path.join(self.tmp, "missing-codex")   # 执行方不可用
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        meta_path = os.path.join(self.data, "runs", run_id, "meta.json")
        with open(meta_path, encoding="utf-8") as fh:
            before = fh.read()
        sessions_before = self.sessions()
        for env in ({}, {"FAKE_SANDBOX_MODE": "nested_denied"}):
            rc, ev = self.run_cli("resume", "--host", "codex", "--host-session", "x1", "--run", run_id,
                                  "--request-file", self.req, env=env)
            self.assertEqual(rc, 3, ev)
            self.assertEqual(ev[-1]["code"], "host_mismatch")
        # 没有执行方会话 ID 的 run 也先报归属
        meta = json.loads(before)
        meta["native_session_id"] = None
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        rc, ev = self.run_cli("resume", "--host", "codex", "--host-session", "x1", "--run", run_id,
                              "--request-file", self.req)
        self.assertEqual((rc, ev[-1]["code"]), (3, "host_mismatch"))
        self.assertEqual(len(self.calls(self.codex_log)), n_calls)
        self.assertEqual(self.sessions(), sessions_before)

    def test_resume_without_host_but_codex_marker_is_rejected(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        rc, ev = self.run_cli("resume", "--host-session", "s1", "--run", run_id, "--request-file", self.req,
                              env={"CODEX_THREAD_ID": "t-1"})
        self.assertEqual((rc, ev[-1]["code"]), (2, "host_required"))

    def test_find_without_session_still_warns_on_default_host(self):
        rc, ev = self.run_cli("find")
        self.assertEqual(rc, 0, ev)
        self.assertIsNone(ev[-1]["host_session"])
        self.assertTrue(ev[-1]["warnings"])

    def test_owner_recheck_under_lock_blocks_stale_snapshot(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        # 快照之后，另一个主窗口的绑定指向了这个 run（归属出现冲突）：持锁复核必须拒绝
        path = os.path.join(self.data, "sessions.json")
        data = self.sessions()
        data["bindings"]["codex:t9#codex#review"] = {"run_id": run_id, "host": "codex", "session": "t9",
                                                     "worker": "codex", "task": "review"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        before_meta, before_sessions, before_rounds = (self.meta(run_id), self.sessions(),
                                                       sorted(os.listdir(os.path.join(self.data, "runs",
                                                                                      run_id, "rounds"))))
        stale = {"version": 1, "bindings": {}}
        n_calls = len(self.calls(self.codex_log))
        rc, ev = self.run_inproc(
            "resume", "--host", "claude", "--host-session", "s1", "--run", run_id, "--request-file", self.req,
            patches=[("agent_bridge.sessions.SessionStore.snapshot", {"return_value": stale})])
        self.assertEqual((rc, ev[-1]["code"]), (3, "host_unknown"))
        self.assertEqual(self.meta(run_id), before_meta)
        self.assertEqual(self.sessions(), before_sessions)
        self.assertEqual(sorted(os.listdir(os.path.join(self.data, "runs", run_id, "rounds"))), before_rounds)
        self.assertEqual(len(self.calls(self.codex_log)), n_calls)

    # ---------------------------------------------------------------- 第 3 轮复审补的测试

    def set_config(self, **changes):
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg.update(changes)
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)

    def failing_prepare(self):
        return ("agent_bridge.core.convert.prepare", {"side_effect": BridgeError("attachment_unreadable", "x")})

    def test_not_dispatched_run_is_not_a_recent_candidate(self):
        self.set_config(recent_hours=12)
        args = ("send", "--level", "review", "--host", "claude", "--project", self.project, "--request-file", self.req)
        rc, ev = self.run_inproc(*args, patches=[self.failing_prepare()])   # 没有会话 ID
        self.assertEqual((rc, ev[-1]["code"]), (2, "attachment_unreadable"))
        rc, ev = self.run_cli(*args)   # 修好后用同一条命令重试：不该被 recent_runs 挡住
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["status"], "completed")

    def test_repeated_new_failures_keep_original_binding(self):
        rc, ev = self.send()
        original = self.sessions()["bindings"]["claude:s1#codex#review"]
        for _ in range(2):
            rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--new",
                                     "--project", self.project, "--request-file", self.req,
                                     patches=[self.failing_prepare()])
            self.assertEqual(rc, 2, ev)
        self.assertEqual(self.sessions()["bindings"]["claude:s1#codex#review"], original)
        self.assertEqual(sorted(self.meta(r)["status"] for r in self.runs()), ["completed", "failed", "failed"])

    def test_failed_running_save_undoes_published_binding(self):
        rc, ev = self.send()
        original = self.sessions()["bindings"]["claude:s1#codex#review"]
        real_save = core.mailbox.save_meta

        def save(run_dir, meta):
            if meta.get("status") == "running":
                raise StorageError("data_dir_unwritable", "x", path=run_dir)
            return real_save(run_dir, meta)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--new",
                                 "--project", self.project, "--request-file", self.req,
                                 patches=[("agent_bridge.core.mailbox.save_meta", {"side_effect": save})])
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_dir_unwritable"))
        self.assertNotIn("accepted", [e["event"] for e in ev])
        self.assertEqual(self.sessions()["bindings"]["claude:s1#codex#review"], original)

    def test_resume_failing_before_dispatch_changes_nothing(self):
        rc, ev = self.send(session="to")
        run_a = ev[-1]["run_id"]
        rc, ev = self.send(session="other")
        run_b = ev[-1]["run_id"]
        before_sessions, before_b = self.sessions(), self.meta(run_b)
        rc, ev = self.run_inproc("resume", "--host", "claude", "--host-session", "to", "--run", run_b,
                                 "--request-file", self.req, patches=[self.failing_prepare()])
        self.assertEqual((rc, ev[-1]["code"]), (2, "attachment_unreadable"))
        self.assertEqual(self.sessions(), before_sessions)
        self.assertEqual(self.sessions()["bindings"]["claude:to#codex#review"]["run_id"], run_a)
        self.assertEqual(self.meta(run_b), before_b)
        rc, ev = self.run_cli("show", "--run", run_b)   # 上一轮的正式回复仍然可读
        self.assertEqual(rc, 0)

    def test_unlock_failure_does_not_override_completed_final(self):
        import fcntl
        real_flock = fcntl.flock

        def flock(fd, op):
            if op == fcntl.LOCK_UN:
                raise OSError(5, "Input/output error")
            return real_flock(fd, op)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
                                 "--request-file", self.req,
                                 patches=[("agent_bridge.fsutil.fcntl.flock", {"side_effect": flock})])
        self.assertEqual(rc, 0, ev)
        self.assertEqual([e["event"] for e in ev], ["accepted", "final"])
        self.assertEqual(ev[-1]["status"], "completed")
        self.assertIn("claude:s1#codex#review", self.sessions()["bindings"])

    def test_reverse_legacy_collision_is_not_matched(self):
        rc, ev = self.send(session="zzz")
        run_y = ev[-1]["run_id"]
        rc, ev = self.send(session="old")
        run_x = ev[-1]["run_id"]
        # 改造成历史数据：Y 是 0.3 写的无字段新键；X 是 0.1.0 里会话 "abc#codex#review" 的旧键
        data = self.sessions()
        data["bindings"] = {"claude:zzz#codex#review": {"run_id": run_y},
                            "claude:abc#codex#review": {"run_id": run_x}}
        with open(os.path.join(self.data, "sessions.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        meta = self.meta(run_x)
        meta["host_session"] = "claude:abc#codex#review"
        with open(os.path.join(self.data, "runs", run_x, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "zzz")
        self.assertEqual([r["run_id"] for r in ev[-1]["runs"]], [run_y])   # 普通历史键仍能找回
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "abc")
        self.assertEqual(ev[-1]["runs"], [])                               # 不把别的对话的旧键认成自己的
        rc, ev = self.send(session="abc")                                  # 也不会误报 binding_exists
        self.assertEqual(rc, 0, ev)
        displaced = self.sessions()["displaced"]
        self.assertEqual([v["run_id"] for v in displaced.values()], [run_x])   # 被挤掉的旧记录保存下来

    def test_log_open_failure_says_worker_may_not_have_started(self):
        def boom(req):
            raise PermissionError(13, "Permission denied", req.stdout_path)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
                                 "--request-file", self.req,
                                 patches=[("agent_bridge.adapters.codex.CodexAdapter.run_round",
                                           {"side_effect": boom, "autospec": False})])
        self.assertEqual(rc, 1, ev)
        final = ev[-1]
        self.assertEqual((final["status"], final["worker_stage"]), ("failed", "launching"))
        self.assertNotIn("worker_status", final)
        self.assertIn("可能没有启动", final["note"])
        self.assertEqual(final["error"]["code"], "data_dir_unwritable")

    def test_structurally_wrong_json_is_data_corrupt(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        with open(os.path.join(self.data, "sessions.json"), "w", encoding="utf-8") as fh:
            fh.write("[]")
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"))
        os.remove(os.path.join(self.data, "sessions.json"))
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            fh.write("[1]")
        rc, ev = self.run_cli("list")
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["unreadable"][0]["code"], "data_corrupt")
        rc, ev = self.run_cli("show", "--run", run_id)
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"))

    def test_show_reports_partial_reply_files(self):
        rc, ev = self.send()
        run_id, rdir = ev[-1]["run_id"], os.path.dirname(ev[-1]["reply_md"])
        os.remove(os.path.join(rdir, "reply.md"))
        meta = self.meta(run_id)
        meta["rounds"][-1]["status"] = "failed"
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        rc, ev = self.run_cli("show", "--run", run_id)
        self.assertEqual(ev[-1]["unconfirmed_reply"], [os.path.join(rdir, "reply.json")])
        rc, ev = self.run_cli("show", "--run", run_id, "--json")
        self.assertIsNone(ev[-1]["reply"])
        self.assertEqual(ev[-1]["unconfirmed_reply"], [os.path.join(rdir, "reply.json")])

    # ---------------------------------------------------------------- 第 4 轮复审补的测试

    def wrap_prepare(self, before):
        """在本轮准备阶段插入别的操作（模拟并发交错），然后照常准备。"""
        real = core._prepare_round

        def wrapped(*a, **kw):
            before()
            return real(*a, **kw)
        return ("agent_bridge.core._prepare_round", {"side_effect": wrapped})

    def test_recent_run_appearing_during_preparation_is_caught_at_commit(self):
        self.set_config(recent_hours=12)

        def other_session_dispatches():
            rc, ev = self.run_cli("send", "--level", "review", "--host", "claude", "--host-session", "other", "--project",
                                  self.project, "--request-file", self.req)
            self.assertEqual(rc, 0, ev)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
                                 "--request-file", self.req, patches=[self.wrap_prepare(other_session_dispatches)])
        self.assertEqual((rc, ev[-1]["code"]), (3, "recent_runs"))
        self.assertNotIn("claude:s1#codex#review", self.sessions()["bindings"])
        self.assertEqual(len(self.calls(self.codex_log)), 1)   # 只有另一个对话的那次
        mine = [r for r in self.runs() if self.meta(r).get("host_session") == "claude:s1"]
        self.assertEqual(self.meta(mine[0])["error"]["code"], "not_dispatched")
        self.assertEqual(self.meta(mine[0])["rounds"], [])

    def test_accepted_write_failure_undoes_commit(self):
        rc, ev = self.send()
        original = self.sessions()["bindings"]["claude:s1#codex#review"]
        real_emit = core.emit

        def emit(obj):
            if obj.get("event") == "accepted":
                raise BrokenPipeError(32, "Broken pipe")
            return real_emit(obj)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--new",
                                 "--project", self.project, "--request-file", self.req,
                                 patches=[("agent_bridge.core.emit", {"side_effect": emit})])
        self.assertEqual(rc, 2)
        self.assertEqual(self.sessions()["bindings"]["claude:s1#codex#review"], original)
        self.assertEqual(len(self.calls(self.codex_log)), 1)
        new = [r for r in self.runs() if r != original["run_id"]]
        self.assertEqual((self.meta(new[0])["error"]["code"], self.meta(new[0])["rounds"]), ("not_dispatched", []))
        # 普通 send 仍认得原绑定
        rc, ev = self.send()
        self.assertEqual((rc, ev[-1]["code"], ev[-1]["run_id"]), (3, "binding_exists", original["run_id"]))

    def test_resume_final_check_uses_original_owner_evidence(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        meta = self.meta(run_id)
        del meta["host"], meta["host_session"]   # 旧记录：归属只能靠绑定
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        before = self.meta(run_id)

        def binding_removed():
            data = self.sessions()
            data["bindings"] = {}
            with open(os.path.join(self.data, "sessions.json"), "w", encoding="utf-8") as fh:
                json.dump(data, fh)
        rc, ev = self.run_inproc("resume", "--host", "claude", "--run", run_id, "--request-file", self.req,
                                 patches=[self.wrap_prepare(binding_removed)])   # 没有会话 ID 也要复核
        self.assertEqual((rc, ev[-1]["code"]), (3, "host_unknown"))
        self.assertEqual(self.meta(run_id), before)
        self.assertEqual(self.sessions()["bindings"], {})
        self.assertEqual(len(self.calls(self.codex_log)), 1)

    def test_unverifiable_legacy_binding_needs_user(self):
        rc, ev = self.send(session="s1")
        run_id = ev[-1]["run_id"]
        data = self.sessions()
        data["bindings"] = {"claude:s1#codex#review": {"run_id": run_id}}   # 0.3 写的无字段键
        with open(os.path.join(self.data, "sessions.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        meta = self.meta(run_id)
        meta["host_session"] = "claude:elsewhere"   # 后来被别的对话续接过
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
        item = ev[-1]["runs"][0]
        self.assertEqual((item["run_id"], item["resumable"], item["unverified"]),
                         (run_id, False, "host_session_changed"))
        self.assertIsNone(ev[-1]["run_id"])
        rc, ev = self.send(session="s1")
        self.assertEqual((rc, ev[-1]["code"]), (3, "binding_unverified"))
        self.assertEqual(ev[-1]["runs"][0]["run_id"], run_id)
        rc, ev = self.send("--new", session="s1")
        self.assertEqual(rc, 0, ev)
        self.assertEqual([v["run_id"] for v in self.sessions()["displaced"].values()], [run_id])

    @unittest.skipIf(IS_ROOT, "root 不受文件权限限制")
    def test_unreadable_legacy_meta_is_listed_not_dropped(self):
        rc, ev = self.send(session="s1")
        run_id = ev[-1]["run_id"]
        data = self.sessions()
        data["bindings"] = {"claude:s1#codex#review": {"run_id": run_id}}
        with open(os.path.join(self.data, "sessions.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        meta_path = os.path.join(self.data, "runs", run_id, "meta.json")
        os.chmod(meta_path, 0)
        try:
            rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
            self.assertEqual([(r["run_id"], r["unverified"]) for r in ev[-1]["runs"]], [(run_id, "unreadable")])
        finally:
            os.chmod(meta_path, 0o600)

    # ---------------------------------------------------------------- 第 5 轮复审补的测试

    def test_broken_pipe_on_final_keeps_completed_result(self):
        real_emit = core.emit

        def emit(obj):
            if obj.get("event") == "final":
                raise BrokenPipeError(32, "Broken pipe")
            return real_emit(obj)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
                                 "--request-file", self.req,
                                 patches=[("agent_bridge.core.emit", {"side_effect": emit})])
        self.assertEqual([e["event"] for e in ev], ["accepted"])
        run_id = ev[0]["run_id"]
        meta = self.meta(run_id)
        self.assertEqual((meta["status"], meta["rounds"][-1]["status"]), ("completed", "completed"))
        rc, out = self.run_cli("show", "--run", run_id)
        self.assertEqual(rc, 0)
        self.assertIn("测试摘要", out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))

    def test_disk_full_during_commit_does_not_block_next_send(self):
        self.set_config(recent_hours=12)
        real_save = core.mailbox.save_meta

        def save(run_dir, meta):
            if meta.get("status") in ("running", "failed"):   # running 登记和随后的 not_dispatched 补偿都写不进去
                raise StorageError("data_io_failed", "No space left on device", path=run_dir)
            return real_save(run_dir, meta)
        rc, ev = self.run_inproc("send", "--level", "review", "--host", "claude", "--host-session", "s1", "--project", self.project,
                                 "--request-file", self.req,
                                 patches=[("agent_bridge.core.mailbox.save_meta", {"side_effect": save})])
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_io_failed"))
        self.assertEqual([self.meta(r)["status"] for r in self.runs()], ["preparing"])
        self.assertEqual(self.calls(self.codex_log), [])
        # 修好磁盘后：同一对话、别的对话的普通 send 都不该被这条半截记录挡住
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        rc, ev = self.send(session="s2", env={})
        self.assertNotEqual(ev[-1].get("runs", [{}])[0].get("status"), "preparing")

    def test_bound_run_stuck_in_preparing_is_ignored(self):
        rc, ev = self.send()
        run_id = ev[-1]["run_id"]
        meta = self.meta(run_id)
        meta["status"] = "preparing"   # 绑定撤不回、meta 又没写成 running 的情况
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)

    # ---------------------------------------------------------------- 第 6 轮复审补的测试

    def test_disk_full_during_resume_keeps_current_binding(self):
        rc, ev = self.send(session="to")
        run_a = ev[-1]["run_id"]
        rc, ev = self.send(session="other")
        run_b = ev[-1]["run_id"]
        before_b = self.meta(run_b)
        real_save = core.mailbox.save_meta
        calls = {"n": 0}

        def save(run_dir, meta):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_save(run_dir, meta)   # running 的 meta 写进去了
            raise StorageError("data_io_failed", "No space left on device", path=run_dir)   # 恢复原记录也失败
        boom = StorageError("data_io_failed", "No space left on device", path="sessions.json")
        rc, ev = self.run_inproc("resume", "--host", "claude", "--host-session", "to", "--run", run_b,
                                 "--request-file", self.req,
                                 patches=[("agent_bridge.core.mailbox.save_meta", {"side_effect": save}),
                                          ("agent_bridge.core.atomic_write_json", {"side_effect": boom})])
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_io_failed"))
        self.assertEqual(self.sessions()["bindings"]["claude:to#codex#review"]["run_id"], run_a)
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "to")
        self.assertEqual(ev[-1]["run_id"], run_a)
        self.assertEqual(len(self.calls(self.codex_log)), 2)   # 执行方没被启动
        # 恢复失败时 B 停在 running；下次续接会把那一轮标成 interrupted，再正常续接
        self.assertEqual(self.meta(run_b)["status"], "running")
        rc, ev = self.run_cli("resume", "--host", "claude", "--host-session", "other", "--run", run_b,
                              "--request-file", self.req)
        self.assertEqual(rc, 0, ev)
        statuses = [r["status"] for r in self.meta(run_b)["rounds"]]
        self.assertEqual(statuses, ["completed", "interrupted", "completed"])
        self.assertEqual(before_b["rounds"][0]["status"], "completed")

    def test_resume_sessions_write_failure_restores_meta(self):
        rc, ev = self.send(session="to")
        run_a = ev[-1]["run_id"]
        rc, ev = self.send(session="other")
        run_b = ev[-1]["run_id"]
        before_b = self.meta(run_b)
        boom = StorageError("data_io_failed", "No space left on device", path="sessions.json")
        rc, ev = self.run_inproc("resume", "--host", "claude", "--host-session", "to", "--run", run_b,
                                 "--request-file", self.req,
                                 patches=[("agent_bridge.core.atomic_write_json", {"side_effect": boom})])
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_io_failed"))
        self.assertEqual(self.sessions()["bindings"]["claude:to#codex#review"]["run_id"], run_a)
        after = self.meta(run_b)
        after.pop("updated"), before_b.pop("updated")
        self.assertEqual(after, before_b)


if __name__ == "__main__":
    unittest.main()
