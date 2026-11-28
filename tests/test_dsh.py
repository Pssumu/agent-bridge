"""DeepSeek Harness（dsh）执行方的测试，用假 dsh CLI，不消耗额度。"""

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
FAKE_DSH = os.path.join(ROOT, "tests", "fake_dsh.py")
FAKE_OC = os.path.join(ROOT, "tests", "fake_opencode.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge.adapters.dsh import DISABLED_ROWS, build_patch  # noqa: E402


class Dsh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-dsh-")
        self.project = os.path.join(self.tmp, "project")
        os.makedirs(self.project)
        self.log = os.path.join(self.tmp, "dsh.log")
        self.cfg_path = os.path.join(self.tmp, "cfg", "config.json")
        self.env = dict(os.environ, AGENT_BRIDGE_CONFIG=self.cfg_path, FAKE_DSH_LOG=self.log, FAKE_DSH_MODE="ok")
        for k in ("AGENT_BRIDGE_HOME", "AGENT_BRIDGE_HOST", "FAKE_DSH_VERSION", "DSH_PERMISSION_MODE"):
            self.env.pop(k, None)
        for k in ("AGENT_BRIDGE_HOST", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "FAKE_SANDBOX_MODE"):
            self.env.pop(k, None)   # 测试不受外层主窗口（例如在 Codex 里跑测试）的标记影响
        self.env["AGENT_BRIDGE_SANDBOX_EXEC"] = os.path.join(ROOT, "tests", "fake_sandbox_exec.py")
        self.env["AGENT_BRIDGE_TESTING"] = "1"
        for f in (FAKE_DSH, FAKE_OC):
            os.chmod(f, os.stat(f).st_mode | stat.S_IXUSR)
        rc, out = self.run_cli("setup", "--non-interactive", "--workers", "deepseek",
                               "--adapter", "deepseek=dsh", "--bin", f"deepseek={FAKE_DSH}",
                               "--model", "deepseek=deepseek-pro", "--effort", "deepseek=high",
                               "--data-dir", "data", "--recent-hours", "0")
        self.assertEqual(rc, 0, out)
        self.req = os.path.join(self.tmp, "req.md")
        with open(self.req, "w", encoding="utf-8") as fh:
            fh.write("# 请审核\n\n内容")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *args, env=None):
        e = dict(self.env, **(env or {}))
        p = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=e, timeout=60)
        events = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
        return p.returncode, events or p.stdout + p.stderr

    def send(self, *extra, session="s1", env=None):
        return self.run_cli("send", "--host", "claude", "--host-session", session, "--project", self.project,
                            "--request-file", self.req, *extra, env=env)

    def calls(self):
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def test_review_readonly_and_resume(self):
        rc, ev = self.send(env={"CODEX_THREAD_ID": "up"})
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["verdict"], "approve")
        run_id, sid = ev[-1]["run_id"], ev[-1]["native_session_id"]
        self.assertTrue(sid.startswith("session-"))
        call = self.calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[:2], ["--profile", "headless"])
        self.assertIn("--json", argv)
        self.assertEqual(argv[-1], "-")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")
        self.assertEqual(argv[argv.index("--approval-policy") + 1], "never")
        self.assertNotIn("--session-id", argv)
        self.assertEqual(call["permission"], "read-only")
        self.assertIsNone(call["codex_marker"])           # 宿主标记已移除
        self.assertEqual(call["cwd"], os.path.realpath(self.project))
        self.assertIn("回复格式", call["stdin"])          # 不强制 schema：格式要求写进请求
        for row in ("tool-bash", "tool-web", "tool-subagent", "agent-instructions", "skill"):
            self.assertIn(f"- id: {row}\n  disabled: true", call["patch"])
        self.assertIn('model: "deepseek-pro"', call["patch"])
        self.assertIn('reasoningEffort: "high"', call["patch"])

        rc, ev = self.run_cli("resume", "--host", "claude", "--host-session", "s1", "--run", run_id,
                              "--request-file", self.req)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["native_session_id"], sid)
        argv = self.calls()[1]["argv"]
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "read-only")   # 续接时重复权限

    def test_old_version_uses_env_only(self):
        rc, ev = self.send(env={"FAKE_DSH_VERSION": "0.2.1-rc.5"})
        self.assertEqual(rc, 2)                                      # 不在已验证范围
        self.assertEqual(ev[-1]["code"], "version_unverified")
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["deepseek"]["allow_unverified_version"] = True
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.send(env={"FAKE_DSH_VERSION": "0.2.1-rc.5", "FAKE_DSH_MODE": "old_final"})
        self.assertEqual(rc, 0, ev)
        call = self.calls()[-1]
        self.assertNotIn("--permission-mode", call["argv"])         # 旧版不认这个开关
        self.assertEqual(call["permission"], "read-only")

    def test_fenced_reply_extracted(self):
        rc, ev = self.send(env={"FAKE_DSH_MODE": "fenced"})
        self.assertEqual(rc, 0, ev)

    def test_error_turn_fails(self):
        rc, ev = self.send(env={"FAKE_DSH_MODE": "error_turn"})
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["error"]["code"], "exit_code")
        self.assertIn("MISSING_CREDENTIAL", json.dumps(ev[-1], ensure_ascii=False))

    def test_runner_error_and_missing_final(self):
        rc, ev = self.send(env={"FAKE_DSH_MODE": "runner_error"})
        self.assertEqual(rc, 1)
        rc, ev = self.send("--new", session="s2", env={"FAKE_DSH_MODE": "no_final"})
        self.assertEqual(rc, 1)
        self.assertEqual(ev[-1]["error"]["code"], "not_completed")

    def test_session_conflicts(self):
        rc, ev = self.send()
        run_id, sid = ev[-1]["run_id"], ev[-1]["native_session_id"]
        rc, ev = self.run_cli("resume", "--host", "claude", "--host-session", "s1", "--run", run_id,
                              "--request-file", self.req, env={"FAKE_DSH_MODE": "resume_mismatch"})
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")
        self.assertEqual(ev[-1]["error"]["first"], sid)
        start = time.monotonic()
        rc, ev = self.send("--new", session="s3", env={"FAKE_DSH_MODE": "late_conflict"})
        self.assertLess(time.monotonic() - start, 40)
        self.assertEqual(ev[-1]["error"]["code"], "session_mismatch")

    def test_timeout(self):
        rc, ev = self.send("--timeout-minutes", "0.03", env={"FAKE_DSH_MODE": "timeout"})
        self.assertEqual(ev[-1]["status"], "timeout")

    def test_implement_refused_until_verified(self):
        """0.5.0：dsh 的写入任务还没通过系统级写入保护验收，在 accepted 之前拒绝，不启动执行方。"""
        before = len(self.calls()) if os.path.exists(self.log) else 0
        rc, ev = self.send("--task", "implement")
        self.assertEqual((rc, ev[-1]["code"]), (2, "write_guard_unavailable"), ev)
        self.assertNotIn("accepted", [e.get("event") for e in ev])
        self.assertEqual(len(self.calls()) if os.path.exists(self.log) else 0, before)

    def test_patch_model_provider_split(self):
        patch = build_patch("openrouter/deepseek-v4", None)
        self.assertIn('provider: "openrouter"', patch)
        self.assertIn('model: "deepseek-v4"', patch)
        self.assertNotIn("agent-default-model", build_patch(None, None))
        self.assertEqual(build_patch(None, None).count("disabled: true"), len(DISABLED_ROWS))

    def test_default_aliases(self):
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "deepseek-oc",
                              "--bin", f"deepseek-oc={FAKE_OC}")
        self.assertEqual(rc, 0, ev)
        with open(self.cfg_path, encoding="utf-8") as fh:
            workers = json.load(fh)["workers"]
        self.assertEqual(workers["deepseek-oc"]["adapter"], "opencode")
        self.assertEqual(workers["deepseek"]["adapter"], "dsh")      # 已有的保留
        tmp_cfg = os.path.join(self.tmp, "cfg2", "config.json")
        rc, ev = self.run_cli("setup", "--non-interactive", "--workers", "deepseek", "--bin", f"deepseek={FAKE_DSH}",
                              "--data-dir", "d2", env={"AGENT_BRIDGE_CONFIG": tmp_cfg})
        self.assertEqual(rc, 0, ev)
        with open(tmp_cfg, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["workers"]["deepseek"]["adapter"], "dsh")   # 新装默认走 dsh

    def test_setup_force_does_not_switch_existing_adapter(self):
        # 已有 opencode 实现的 deepseek：--force 不会因为内置别名改动而换实现
        with open(self.cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["deepseek"].update(adapter="opencode", bin=FAKE_OC)
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "deepseek")
        self.assertEqual(rc, 0, ev)
        with open(self.cfg_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["workers"]["deepseek"]["adapter"], "opencode")


if __name__ == "__main__":
    unittest.main()
