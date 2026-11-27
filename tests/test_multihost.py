"""多主窗口（Claude Code / Codex）与 Claude 执行方的测试。全部用假 CLI，不消耗额度。

运行：python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "scripts", "agent-bridge")
FAKE_CODEX = os.path.join(ROOT, "tests", "fake_codex.py")
FAKE_OC = os.path.join(ROOT, "tests", "fake_opencode.py")
FAKE_CLAUDE = os.path.join(ROOT, "tests", "fake_claude.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge.hosts import run_owner  # noqa: E402


class MultiHost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-mh-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.claude_log = os.path.join(self.tmp, "claude.log")
        self.codex_log = os.path.join(self.tmp, "codex.log")
        self.cfg_path = os.path.join(self.tmp, "cfg", "config.json")
        self.env = dict(os.environ, AGENT_BRIDGE_CONFIG=self.cfg_path,
                        FAKE_CLAUDE_LOG=self.claude_log, FAKE_CODEX_LOG=self.codex_log,
                        FAKE_CODEX_MODE="ok", FAKE_CLAUDE_MODE="ok", FAKE_OC_MODE="ok")
        for k in ("AGENT_BRIDGE_HOME", "AGENT_BRIDGE_HOST", "FAKE_CLAUDE_VERSION"):
            self.env.pop(k, None)
        for k in ("AGENT_BRIDGE_HOST", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "FAKE_SANDBOX_MODE"):
            self.env.pop(k, None)   # 测试不受外层主窗口（例如在 Codex 里跑测试）的标记影响
        self.env["AGENT_BRIDGE_SANDBOX_EXEC"] = os.path.join(ROOT, "tests", "fake_sandbox_exec.py")
        self.env["AGENT_BRIDGE_TESTING"] = "1"
        for f in (FAKE_CODEX, FAKE_OC, FAKE_CLAUDE):
            os.chmod(f, os.stat(f).st_mode | stat.S_IXUSR)
        rc, out = self.run_cli(
            "setup", "--non-interactive", "--main-agents", "claude,codex",
            "--workers", "codex,claude,deepseek",
            "--bin", f"codex={FAKE_CODEX}", "--bin", f"claude={FAKE_CLAUDE}", "--bin", f"deepseek={FAKE_OC}", "--adapter", "deepseek=opencode",
            "--model", "codex=gpt-test", "--model", "claude=sonnet", "--effort", "claude=high",
            "--model", "deepseek=deepseek/test", "--role", "claude=负责复查",
            "--default-worker", "codex", "--data-dir", "data", "--recent-hours", "12")
        self.assertEqual(rc, 0, out)
        self.setup_event = out[-1]
        self.data = os.path.join(self.tmp, "cfg", "data")
        self.req = self.write("req.md", "# 请审核方案\n\n内容")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -------------------------------------------------------------- helpers

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def run_cli(self, *args, env=None, timeout=60):
        e = dict(self.env, **(env or {}))
        p = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=e, timeout=timeout)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        return p.returncode, events or p.stdout + p.stderr

    def send(self, host, *extra, session="s1", env=None):
        return self.run_cli("send", "--host", host, "--host-session", session, "--project", self.project,
                            "--request-file", self.req, *extra, env=env)

    def resume(self, host, run_id, session="s1", env=None):
        return self.run_cli("resume", "--host", host, "--host-session", session, "--run", run_id,
                            "--project", self.project, "--request-file", self.req, env=env)

    def claude_calls(self):
        with open(self.claude_log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def meta(self, run_id):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def sessions(self):
        with open(os.path.join(self.data, "sessions.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def write_meta(self, run_id, meta):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)

    def snapshot_state(self, run_id):
        rounds = sorted(os.listdir(os.path.join(self.data, "runs", run_id, "rounds")))
        return self.meta(run_id), self.sessions(), rounds

    # -------------------------------------------------------------- setup / 默认执行方

    def test_setup_picks_non_self_default_per_host(self):
        self.assertEqual(self.setup_event["default_worker"], "codex")
        self.assertEqual(self.setup_event["default_worker_by_host"], {"codex": "claude"})
        self.assertEqual(self.setup_event["main_agents"], ["claude", "codex"])

    def test_setup_force_keeps_unlisted_workers_and_settings(self):
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "codex",
                              "--model", "codex=gpt-other")
        self.assertEqual(rc, 0, ev)
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(set(cfg["workers"]), {"codex", "claude", "deepseek"})
        self.assertEqual(cfg["workers"]["codex"]["model"], "gpt-other")
        self.assertEqual(cfg["workers"]["claude"]["model"], "sonnet")
        self.assertEqual(cfg["workers"]["claude"]["role_note"], "负责复查")
        self.assertEqual(cfg["default_worker_by_host"], {"codex": "claude"})

    def test_setup_rejects_self_default(self):
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--default-worker-by-host", "codex=codex")
        self.assertEqual(rc, 2)
        self.assertEqual(ev[-1]["code"], "self_dispatch")

    def test_self_dispatch_rejected(self):
        rc, ev = self.send("codex", "--worker", "codex")
        self.assertEqual(rc, 2)
        self.assertEqual(ev[-1]["code"], "self_dispatch")
        rc, ev = self.send("claude", "--worker", "claude")
        self.assertEqual(rc, 2)
        self.assertEqual(ev[-1]["code"], "self_dispatch")

    def test_host_from_env_and_default(self):
        rc, ev = self.run_cli("send", "--project", self.project, "--request-file", self.req,
                              "--host-session", "e1", env={"AGENT_BRIDGE_HOST": "codex"})
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["worker"], "claude")      # codex 主窗口的默认执行方
        self.assertEqual(self.meta(ev[-1]["run_id"])["host"], "codex")
        # 没有 --host、也没有 AGENT_BRIDGE_HOST，但环境里有 Codex 标记：不再默认 claude，报 host_required
        rc, ev = self.run_cli("send", "--project", self.project, "--request-file", self.req,
                              "--host-session", "e2", env={"CODEX_THREAD_ID": "t-1"})
        self.assertEqual(rc, 2, ev)
        self.assertEqual(ev[-1]["code"], "host_required")
        # 只有 Claude 标记或没有标记：仍默认 claude（旧行为），回执里带提醒
        rc, ev = self.run_cli("send", "--project", self.project, "--request-file", self.req,
                              "--host-session", "e3", env={"CLAUDECODE": "1"})
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[0]["worker"], "codex")
        self.assertEqual(self.meta(ev[-1]["run_id"])["host"], "claude")
        self.assertTrue(any("--host" in w for w in ev[0]["warnings"]))

    # -------------------------------------------------------------- Claude 执行方

    def test_codex_host_dispatches_claude_readonly(self):
        env = {"CLAUDECODE": "1", "CODEX_THREAD_ID": "t-up", "AGENT_BRIDGE_HOST": "codex",
               "CODEX_SANDBOX": "seatbelt", "CLAUDE_CODE_SIMPLE": "1", "CLAUDE_CODE_OAUTH_TOKEN": "tok"}
        rc, ev = self.send("codex", env=env)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["verdict"], "approve")
        call = self.claude_calls()[0]
        argv = call["argv"]
        for flag in ("-p", "--safe-mode", "--strict-mcp-config", "--verbose"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], "mcp__*")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        schema = json.loads(argv[argv.index("--json-schema") + 1])   # 传的是 JSON 文本
        self.assertIn("verdict", schema["properties"])
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertNotIn("--resume", argv)
        self.assertNotIn("--bare", argv)
        self.assertEqual(call["cwd"], os.path.realpath(self.project))
        self.assertIn("请审核方案", call["stdin"])
        self.assertIn("主窗口 agent（codex）", call["stdin"])
        # 宿主标记被移除；沙箱提示和认证变量保留
        self.assertEqual(call["env"], {"CODEX_SANDBOX": "seatbelt", "CLAUDE_CODE_OAUTH_TOKEN": "tok"})

    def test_claude_resume_keeps_session(self):
        rc, ev = self.send("codex")
        run_id, sid = ev[-1]["run_id"], ev[-1]["native_session_id"]
        rc, ev = self.resume("codex", run_id)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["native_session_id"], sid)
        argv = self.claude_calls()[1]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], sid)
        self.assertIn("--safe-mode", argv)      # 续接用同一组隔离参数

    def test_claude_error_result_fails(self):
        rc, ev = self.send("codex", env={"FAKE_CLAUDE_MODE": "is_error"})
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["status"], "failed")
        self.assertEqual(ev[-1]["error"]["code"], "exit_code")

    def test_claude_missing_or_duplicate_result_not_completed(self):
        for mode in ("no_structured", "multi_result"):
            rc, ev = self.send("codex", "--new", session=mode, env={"FAKE_CLAUDE_MODE": mode})
            self.assertEqual(rc, 1, (mode, ev))
            self.assertEqual(ev[-1]["error"]["code"], "not_completed", mode)
            self.assertTrue(ev[-1]["error"]["diagnostics"], mode)

    def test_claude_first_round_session_conflict(self):
        rc, ev = self.send("codex", env={"FAKE_CLAUDE_MODE": "init_result_conflict"})
        self.assertEqual(rc, 1)
        err = ev[-1]["error"]
        self.assertEqual(err["code"], "session_mismatch")
        self.assertNotEqual(err["first"], err["got"])
        meta = self.meta(ev[-1]["run_id"])
        self.assertEqual(meta["native_session_id"], err["first"])   # 首个确认的 ID 已持久化，冲突 ID 只进诊断

    def test_claude_resume_mismatch_keeps_record(self):
        rc, ev = self.send("codex")
        run_id, sid = ev[-1]["run_id"], ev[-1]["native_session_id"]
        rc, ev = self.resume("codex", run_id, env={"FAKE_CLAUDE_MODE": "resume_mismatch"})
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")
        self.assertEqual(ev[-1]["error"]["first"], sid)
        self.assertEqual(self.meta(run_id)["native_session_id"], sid)

    def test_claude_late_conflict_stops_immediately(self):
        start = time.monotonic()
        rc, ev = self.send("codex", env={"FAKE_CLAUDE_MODE": "late_conflict"})
        self.assertLess(time.monotonic() - start, 40)
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")

    def test_claude_timeout(self):
        rc, ev = self.send("codex", "--timeout-minutes", "0.03", env={"FAKE_CLAUDE_MODE": "timeout"})
        self.assertEqual(ev[-1]["status"], "timeout")

    def test_claude_version_gate(self):
        for version, code in (("2.2.0 (Claude Code)", "version_unverified"),
                              ("2.1.300 (Claude Code)", "version_unverified"), ("garbage", "version_probe_failed")):
            rc, ev = self.send("codex", "--new", env={"FAKE_CLAUDE_VERSION": version})
            self.assertEqual(rc, 2, version)
            self.assertEqual(ev[-1]["code"], code, version)
        rc, ev = self.send("codex", env={"FAKE_CLAUDE_VERSION": "2.1.400 (Claude Code)"})
        self.assertEqual(rc, 0, ev)
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["claude"]["allow_unverified_version"] = True
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.send("codex", "--new", env={"FAKE_CLAUDE_VERSION": "3.0.0 (Claude Code)"})
        self.assertEqual(rc, 0, ev)
        self.assertTrue(any("version_unverified" in w for w in ev[0]["warnings"]))
        rc, ev = self.send("codex", "--new", env={"FAKE_CLAUDE_VERSION": "garbage"})
        self.assertEqual((rc, ev[-1]["code"]), (2, "version_probe_failed"))   # 覆盖放行不了探测失败

    def test_claude_implement_from_codex_host(self):
        rc, ev = self.send("codex", "--task", "implement", "--worker", "claude")
        self.assertEqual(rc, 0, ev)
        final = ev[-1]
        self.assertEqual((final["status"], final["result"]), ("completed", "done"))
        self.assertEqual(final["changes"]["added"], ["hello.txt"])
        argv = self.claude_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob,Edit,Write")
        i = argv.index("--allowedTools")
        self.assertEqual(argv[i + 1:argv.index("--disallowedTools")],
                         ["Read", "Grep", "Glob", "Edit(./**)", "Write(./**)"])   # 写入只批准项目目录
        self.assertNotIn("Bash", " ".join(argv))
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        self.assertIn("files_changed", schema["properties"])                 # 用写入任务的 schema
        self.assertIn("写入任务", self.claude_calls()[0]["stdin"])
        # 续接：同一组写入参数，同一会话
        rc, ev = self.resume("codex", final["run_id"])
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["native_session_id"], final["native_session_id"])
        argv2 = self.claude_calls()[1]["argv"]
        self.assertEqual(argv2[argv2.index("--tools") + 1], "Read,Grep,Glob,Edit,Write")
        self.assertIn("--resume", argv2)

    def test_claude_review_stays_read_only(self):
        rc, ev = self.send("codex", "--worker", "claude")
        self.assertEqual(rc, 0, ev)
        argv = self.claude_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertNotIn("Edit", " ".join(argv))
        self.assertFalse(os.path.exists(os.path.join(self.project, "hello.txt")))

    def test_claude_implement_still_blocked_for_claude_host(self):
        rc, ev = self.send("claude", "--task", "implement", "--worker", "claude")
        self.assertEqual((rc, ev[-1]["code"]), (2, "self_dispatch"))

    def test_codex_adapter_second_thread_is_conflict(self):
        start = time.monotonic()
        rc, ev = self.send("claude", env={"FAKE_CODEX_MODE": "second_thread"})
        self.assertLess(time.monotonic() - start, 40)
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")
        self.assertEqual(self.meta(ev[-1]["run_id"])["native_session_id"], ev[-1]["error"]["first"])

    # -------------------------------------------------------------- 归属与隔离

    def test_cross_host_resume_refused_without_changes(self):
        rc, ev = self.send("claude")       # claude 主窗口 → codex 执行方
        run_id = ev[-1]["run_id"]
        before = self.snapshot_state(run_id)
        rc, ev = self.resume("codex", run_id, session="c1")
        self.assertEqual(rc, 3)
        self.assertEqual(ev[-1]["code"], "host_mismatch")
        self.assertEqual(ev[-1]["run_host"], "claude")
        self.assertEqual(ev[-1]["current_host"], "codex")
        self.assertEqual(self.snapshot_state(run_id), before)

    def test_conflicting_record_is_host_unknown_and_untouched(self):
        rc, ev = self.send("claude")
        run_id = ev[-1]["run_id"]
        meta = self.meta(run_id)
        meta["host_session"] = "codex:s9"   # 旧版跨宿主续接留下的矛盾记录
        self.write_meta(run_id, meta)
        before = self.snapshot_state(run_id)
        for host in ("claude", "codex"):
            rc, ev = self.resume(host, run_id)
            self.assertEqual(rc, 3, host)
            self.assertEqual(ev[-1]["code"], "host_unknown", host)
        self.assertEqual(self.snapshot_state(run_id), before)
        rc, ev = self.run_cli("list")
        item = next(r for r in ev[-1]["runs"] if r["run_id"] == run_id)
        self.assertIsNone(item["host"])
        self.assertIn("owner_conflict", item)

    def test_missing_host_field_derived_and_filled(self):
        rc, ev = self.send("claude")
        run_id = ev[-1]["run_id"]
        meta = self.meta(run_id)
        del meta["host"]
        self.write_meta(run_id, meta)
        rc, ev = self.resume("claude", run_id)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(self.meta(run_id)["host"], "claude")

    def test_run_owner_rules(self):
        self.assertEqual(run_owner({"host": "claude"})["host"], "claude")
        self.assertEqual(run_owner({"host": "claude"})["source"], "recorded")
        self.assertEqual(run_owner({"host_session": "codex:x"})["host"], "codex")
        self.assertIsNone(run_owner({})["host"])
        self.assertFalse(run_owner({})["conflict"])
        self.assertTrue(run_owner({"host": "claude"}, {"codex"})["conflict"])
        self.assertTrue(run_owner({}, {"claude", "codex"})["conflict"])

    def test_two_hosts_same_session_string_isolated(self):
        rc, ev = self.send("claude", "--worker", "deepseek", session="same")
        self.assertEqual(rc, 0, ev)
        run_a = ev[-1]["run_id"]
        rc, ev = self.send("codex", "--worker", "deepseek", session="same")
        self.assertEqual(rc, 0, ev)            # 不被另一个主窗口的近期记录拦住
        run_b = ev[-1]["run_id"]
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "same")
        self.assertEqual(ev[-1]["run_id"], run_a)
        rc, ev = self.run_cli("find", "--host", "codex", "--host-session", "same")
        self.assertEqual(ev[-1]["run_id"], run_b)
        self.assertEqual(ev[-1]["runs"][0]["host"], "codex")

    def test_recent_runs_only_same_host(self):
        self.assertEqual(self.send("codex", "--worker", "deepseek", session="old")[0], 0)
        rc, ev = self.send("codex", "--worker", "deepseek", session="new")
        self.assertEqual(rc, 3)
        self.assertEqual(ev[-1]["code"], "recent_runs")
        self.assertEqual(ev[-1]["runs"][0]["host"], "codex")
        rc, ev = self.send("claude", "--worker", "deepseek", session="new")
        self.assertEqual(rc, 0, ev)

    def test_find_prefers_new_key_over_legacy(self):
        rc, ev = self.send("claude", session="s1")
        run_new = ev[-1]["run_id"]
        rc, ev = self.send("claude", session="other")
        rc, ev = self.send("claude", "--new", session="other")
        run_old = ev[-1]["run_id"]
        path = os.path.join(self.data, "sessions.json")
        data = self.sessions()
        data["bindings"]["claude:s1"] = {"run_id": run_old, "bound": "x"}   # 旧格式键指向另一个 run
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "s1")
        ids = [r["run_id"] for r in ev[-1]["runs"]]
        self.assertEqual(ids, [run_new])
        self.assertEqual(ev[-1]["run_id"], run_new)

    def test_find_without_session_gives_hint(self):
        rc, ev = self.run_cli("find", "--host", "codex")
        self.assertEqual(rc, 0)
        self.assertEqual(ev[-1]["runs"], [])
        self.assertIn("list --project", ev[-1]["hint"])

    def test_list_works_on_readonly_data_dir(self):
        self.send("claude")
        locks = os.path.join(self.data, "locks")
        shutil.rmtree(locks, ignore_errors=True)
        os.chmod(self.data, 0o555)
        try:
            rc, ev = self.run_cli("list")
            self.assertEqual(rc, 0, ev)
            self.assertEqual(ev[-1]["runs"][0]["host"], "claude")
        finally:
            os.chmod(self.data, 0o755)


class InstallScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-inst-")
        self.skills = os.path.join(self.tmp, "skills")
        self.links = os.path.join(self.tmp, "links")
        self.bin = os.path.join(self.tmp, "bin")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, *args):
        p = subprocess.run(["bash", os.path.join(ROOT, "install.sh"), "--skills-dir", self.skills,
                            "--link-to", self.links, "--bin-dir", self.bin, "--no-setup", *args],
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def test_copy_after_link_replaces_link(self):
        rc, out = self.install("--mode", "link")
        self.assertEqual(rc, 0, out)
        target = os.path.join(self.skills, "agent-bridge")
        self.assertTrue(os.path.islink(target))
        rc, out = self.install("--mode", "copy")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.islink(target))
        self.assertTrue(os.path.isfile(os.path.join(target, "SKILL.md")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, ".agent-bridge-install")))   # 没写进仓库

    def check(self, path_dirs):
        env = dict(os.environ, PATH=os.pathsep.join(path_dirs), HOME=self.tmp)
        p = subprocess.run(["/bin/bash", os.path.join(ROOT, "install.sh"), "--check"], capture_output=True,
                           text=True, timeout=120, env=env)
        return p.returncode, p.stdout + p.stderr

    def shim_dir(self, name, tools, python=None):
        """只放指定工具的 PATH 目录。python 给出时，用一个报告该版本的假 python3。"""
        d = os.path.join(self.tmp, name)
        os.makedirs(d)
        for tool in tools:
            real = shutil.which(tool)
            if real:
                os.symlink(real, os.path.join(d, tool))
        if python:
            fake = os.path.join(d, "python3")
            with open(fake, "w") as fh:
                fh.write(f"#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'Python {python}'; exit 0; fi\nexit 1\n")
            os.chmod(fake, 0o755)
        return d

    def test_check_lists_workers_from_registry(self):
        d = self.shim_dir("all", ["git", "ps", "head", "sed", "grep", "python3", "dirname", "printf"])
        rc, out = self.check([d, "/usr/bin", "/bin"])
        self.assertEqual(rc, 0, out)
        for kind in ("codex", "claude", "dsh", "opencode"):
            self.assertIn(kind, out)

    def test_check_old_python_reports_missing_and_skips_workers(self):
        d = self.shim_dir("oldpy", ["git", "ps", "head", "dirname"], python="3.8.10")
        rc, out = self.check([d, "/bin"])
        self.assertEqual(rc, 1, out)
        self.assertIn("missing  python3", out)
        self.assertIn("需要 Python 3.9+", out)

    def test_check_missing_git(self):
        d = self.shim_dir("nogit", ["ps", "python3", "head", "dirname"])
        rc, out = self.check([d, "/bin"])
        self.assertEqual(rc, 1, out)
        self.assertIn("missing  git", out)

    def test_named_copy(self):
        rc, out = self.install("--mode", "copy", "--name", "agent-bridge-dev")
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.skills, "agent-bridge-dev", "SKILL.md"), encoding="utf-8") as fh:
            self.assertIn("name: agent-bridge-dev\n", fh.read())
        self.assertTrue(os.path.islink(os.path.join(self.links, "agent-bridge-dev")))
        with open(os.path.join(ROOT, "SKILL.md"), encoding="utf-8") as fh:
            self.assertIn("name: agent-bridge\n", fh.read())
        rc, out = self.install("--mode", "link", "--name", "agent-bridge-dev2")
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
