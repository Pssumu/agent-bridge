"""第三期第 1 步：写入范围契约（单 --project、目录身份、全局串行、续接范围不变）+ identity 修复。

运行：python3 -m unittest tests.test_phase3 -v
"""

import contextlib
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

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from agent_bridge import identity, write_scope          # noqa: E402
from agent_bridge.errors import BridgeError, NeedsUser  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_phase2 as p2   # noqa: E402  只导入模块：把 Phase2 类放进本模块会让它的用例再跑一遍

CLI, CODEX_OK, IMPL_REPLY, FAKE, oc_lines = p2.CLI, p2.CODEX_OK, p2.IMPL_REPLY, p2.FAKE, p2.oc_lines


class WriteScopeUnit(unittest.TestCase):
    """write_scope 模块本身：不跑执行方。主目录用临时 HOME 模拟。"""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ab-p3u-"))
        self.home = os.path.join(self.tmp, "home")
        self.data = os.path.join(self.home, "data")
        self.proj = os.path.join(self.home, "proj")
        for d in (self.data, self.proj):
            os.makedirs(d)
        patcher = mock.patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def refused(self, path):
        with self.assertRaises(BridgeError) as cm:
            write_scope.check_project(path, self.data)
        return cm.exception

    def test_accepts_plain_project_and_records_identity(self):
        got = write_scope.check_project(self.proj, self.data)
        st = os.stat(self.proj)
        self.assertEqual(got, {"path": self.proj, "dev": st.st_dev, "ino": st.st_ino})

    def test_refuses_root_home_and_ancestors(self):
        for path in ("/", self.home, self.tmp, os.path.dirname(self.tmp), self.home + "/proj/.."):
            self.assertEqual(self.refused(path).code, "project_not_allowed", path)

    def test_refuses_data_dir_its_ancestors_and_children(self):
        inner = os.path.join(self.data, "runs", "x")
        os.makedirs(inner)
        outer = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(outer, "d"))
        # 数据目录放在主目录之外，单独验证“包含数据目录的目录”
        data2 = os.path.join(outer, "d")
        for path, data in ((self.data, self.data), (inner, self.data), (outer, data2)):
            with self.assertRaises(BridgeError) as cm:
                write_scope.check_project(path, data)
            self.assertEqual(cm.exception.code, "project_not_allowed", path)

    def test_symlink_alias_of_forbidden_dir_is_refused(self):
        link = os.path.join(self.proj, "to-data")
        os.symlink(self.data, link)
        self.assertEqual(self.refused(link).code, "project_not_allowed")

    @unittest.skipUnless(sys.platform == "darwin", "大小写不敏感的文件系统别名只在 macOS 上测")
    def test_case_alias_is_canonicalized_and_refused(self):
        alias = self.data.upper() if os.path.exists(self.data.upper()) else None
        if not alias:
            self.skipTest("文件系统大小写敏感")
        self.assertEqual(self.refused(alias).code, "project_not_allowed")
        got = write_scope.check_project(self.proj.upper(), self.data)
        self.assertEqual(got["path"], self.proj)   # 记录文件系统里的真实大小写

    def test_control_characters_refused(self):
        bad = os.path.join(self.home, "a\nb")
        os.makedirs(bad)
        self.assertEqual(self.refused(bad).code, "project_not_allowed")

    def test_missing_dir(self):
        self.assertEqual(self.refused(os.path.join(self.home, "nope")).code, "project_missing")

    def test_verify_detects_rename_and_replacement(self):
        reg = write_scope.check_project(self.proj, self.data)
        self.assertEqual(write_scope.verify_project(reg, self.data)["ino"], reg["ino"])
        keep = os.path.join(self.tmp, "keep")
        os.mkdir(keep)                                  # 占住旧 inode 号，替换后的目录一定拿到新号
        os.rename(self.proj, os.path.join(self.home, "moved"))
        os.mkdir(self.proj)
        with self.assertRaises(NeedsUser) as cm:
            write_scope.verify_project(reg, self.data)
        self.assertEqual(cm.exception.code, "write_scope_changed")
        shutil.rmtree(self.proj)
        with self.assertRaises(NeedsUser) as cm:       # 目录没了
            write_scope.verify_project(reg, self.data)
        self.assertEqual((cm.exception.code, cm.exception.details["reason"]),
                         ("write_scope_changed", "project_missing"))

    def test_round_tmp_is_private(self):
        path = write_scope.make_round_tmp(self.tmp)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
        os.chmod(path, 0o777)
        write_scope.make_round_tmp(self.tmp)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)


class IdentityUnit(unittest.TestCase):
    def test_unknown_host_matches_adapter_worker_or_agent(self):
        dsh = {"adapter": "dsh"}
        self.assertTrue(identity.is_self("deepseek", dsh, "deepseek"))   # 执行方名 / agent 名
        self.assertTrue(identity.is_self("deepseek", dsh, "ds"))         # agent 名
        self.assertTrue(identity.is_self("dsh", dsh, "ds"))              # adapter 名
        self.assertTrue(identity.is_self("oc", {"adapter": "opencode"}, "oc"))
        self.assertTrue(identity.is_self("opencode", {"adapter": "opencode"}, "oc"))
        self.assertFalse(identity.is_self("kimi", {"adapter": "opencode"}, "oc"))
        self.assertFalse(identity.is_self("claude", dsh, "deepseek"))     # 已知主窗口按 agent 比较


class Phase3(unittest.TestCase):
    """走 CLI 的端到端测试，复用第二期的测试夹具（oc = opencode adapter，支持 implement）。"""
    setUp = p2.Phase2.setUp
    tearDown = p2.Phase2.tearDown
    script = p2.Phase2.script
    cli = p2.Phase2.cli
    send = p2.Phase2.send
    meta = p2.Phase2.meta
    calls = p2.Phase2.calls
    _plant_marker = p2.Phase2._plant_marker
    _reap = staticmethod(p2.Phase2._reap)
    edit_meta = p2.Phase2.edit_meta

    def impl(self, session, *extra, project=None, env=None):
        return self.cli("send", "--host", "claude", "--worker", "oc", "--task", "implement",
                        "--project", project or self.project, "--request-file", self.req,
                        "--host-session", session, *extra, env=env)

    def impl_resume(self, run_id, *extra, session="a"):
        return self.cli("resume", "--host", "claude", "--run", run_id, "--request-file", self.req,
                        "--host-session", session, *extra)

    def other_project(self):
        path = os.path.join(self.tmp, "project-b")
        os.makedirs(path, exist_ok=True)
        return path

    def hold_implement(self, project):
        """在后台跑一个挂起的写入任务，返回 Popen（已读到 accepted）。"""
        self.script({"lines": oc_lines(IMPL_REPLY)[:1], "hang": 20})
        p = subprocess.Popen([sys.executable, CLI, "send", "--host", "claude", "--worker", "oc", "--task",
                              "implement", "--project", project, "--request-file", self.req,
                              "--host-session", "hold"], stdout=subprocess.PIPE, text=True, env=self.env)
        self.addCleanup(self._reap, p)
        line = p.stdout.readline()
        self.assertIn('"accepted"', line)
        return p, json.loads(line)

    # ------------------------------------------------------------------ 范围登记

    def test_implement_records_write_scope_and_private_tmp(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        self.assertEqual(rc, 0, ev)
        accepted, final = ev[0], ev[-1]
        real = os.path.realpath(self.project)
        st = os.stat(real)
        meta = self.meta(final["run_id"])
        self.assertEqual(meta["write_scope"]["project"], {"path": real, "dev": st.st_dev, "ino": st.st_ino})
        self.assertEqual(meta["project_dir"], real)
        scope = meta["rounds"][0]["write_scope"]
        self.assertEqual(accepted["write_scope"], scope)
        self.assertEqual((scope["project"], scope["state"]), (real, []))
        rounds_dir = os.path.join(os.path.realpath(accepted["run_dir"]), "rounds")
        self.assertEqual(os.path.dirname(os.path.dirname(os.path.realpath(scope["tmp"]))), rounds_dir, scope)
        self.assertEqual(os.path.basename(scope["tmp"]), "tmp")
        self.assertEqual(stat.S_IMODE(os.stat(scope["tmp"]).st_mode), 0o700)
        # 续接：每轮一个新的私有临时目录，项目范围不变
        rc, ev = self.impl_resume(final["run_id"])
        self.assertEqual(rc, 0, ev)
        scope2 = self.meta(final["run_id"])["rounds"][1]["write_scope"]
        self.assertEqual(scope2["project"], real)
        self.assertNotEqual(scope2["tmp"], scope["tmp"])
        self.assertTrue(os.path.isdir(scope2["tmp"]))

    def test_review_has_no_write_scope(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        self.assertNotIn("write_scope", ev[0])
        self.assertNotIn("write_scope", self.meta(ev[-1]["run_id"]))

    def test_forbidden_projects_refused_before_anything(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        before = self.calls()
        runs = os.path.join(self.data, "runs")
        n_runs = len(os.listdir(runs)) if os.path.isdir(runs) else 0
        for project, env in ((self.data, None), (os.path.join(self.tmp, "cfg"), None), ("/", None),
                             (home, {"HOME": home}), (self.tmp, {"HOME": home})):
            rc, ev = self.impl("a", project=project, env=env)
            self.assertEqual((rc, ev[-1]["code"]), (2, "project_not_allowed"), (project, ev))
        self.assertEqual(self.calls(), before)
        self.assertEqual(len(os.listdir(runs)) if os.path.isdir(runs) else 0, n_runs)
        # 只读审核不受这些规则限制（读不限）
        rc, ev = self.send("--new", session="r")
        self.assertEqual(rc, 0, ev)

    # ------------------------------------------------------------------ 全局串行

    def test_implement_serialized_across_projects(self):
        first, _ = self.hold_implement(self.project)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        deadline = time.monotonic() + 10
        while self.calls() < 1 and time.monotonic() < deadline:   # 等挂起的那个执行方记下自己的调用
            time.sleep(0.05)
        before = self.calls()
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (2, "busy"), ev)
        self.assertIn("全局串行", ev[-1]["message"])
        self.assertEqual(self.calls(), before)
        self.script(CODEX_OK)
        rc, ev = self.send(session="c")          # 只读审核不受影响
        self.assertEqual(rc, 0, ev)
        first.send_signal(signal.SIGTERM)          # 正常停止：桥接层停掉执行方、写终态、释放全局锁
        first.stdout.read()
        first.wait(timeout=60)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual(rc, 0, ev)

    def test_pending_marker_on_other_project_blocks_new_implement(self):
        self.script({"lines": oc_lines(IMPL_REPLY), "child": {"setsid": True}})
        rc, ev = self.impl("a")
        self.assertEqual(rc, 1, ev)
        run_a, marker = ev[-1]["run_id"], ev[-1]["cleanup_pending"]["id"]
        self.script({"lines": oc_lines(IMPL_REPLY)})
        before = self.calls()
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        self.assertEqual(ev[-1]["markers"][0]["run_id"], run_a)
        self.assertEqual(self.calls(), before)
        rc, ev = self.cli("release", "--run", run_a, "--marker", marker)
        self.assertEqual(rc, 0, ev)
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual(rc, 0, ev)

    def test_crashed_bridge_on_other_project_blocks_until_group_gone(self):
        """桥接进程被 SIGKILL：全局锁随进程释放，但清理记录还在 → 别的项目也不能开始写入；组没了自动解除。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        self.assertEqual(rc, 0, ev)
        run_a = ev[-1]["run_id"]
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            self._plant_marker(run_a, live.pid)
            rc, ev = self.impl("b", project=self.other_project())
            self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
            self.assertTrue(ev[-1]["markers"][0]["auto_release"])
        finally:
            live.kill()
            live.wait()
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual(rc, 0, ev)
        self.assertEqual(self.meta(run_a)["rounds"][0]["cleanup_released"]["by"], "auto")

    def test_release_waits_for_global_implement_lock(self):
        self.script({"lines": oc_lines(IMPL_REPLY), "child": {"setsid": True}})
        rc, ev = self.impl("a")
        run_a, marker = ev[-1]["run_id"], ev[-1]["cleanup_pending"]["id"]
        path = os.path.join(self.data, "locks", "implement.lock")
        with open(path, "a+") as fh:                    # 模拟另一个写入任务持有全局锁
            fcntl.flock(fh, fcntl.LOCK_EX)
            rc, ev = self.cli("release", "--run", run_a, "--marker", marker)
            self.assertEqual((rc, ev[-1]["code"]), (2, "busy"), ev)
            self.assertIn("cleanup_pending", self.meta(run_a)["rounds"][0])
            # 续接同样要先拿全局锁
            rc, ev = self.impl_resume(run_a)
            self.assertEqual((rc, ev[-1]["code"]), (2, "busy"), ev)
        rc, ev = self.cli("release", "--run", run_a, "--marker", marker)
        self.assertEqual(rc, 0, ev)

    def test_terminal_write_failure_leaves_marker_that_blocks_other_projects(self):
        """终态写盘失败（模拟：完成后 meta 写不进去）：清理记录留在磁盘上，下一次写入按待清理处理。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_a = ev[-1]["run_id"]
        # 构造“终态没写进去”的磁盘状态：最后一轮仍是 running、带无进程组证据的清理记录
        self._plant_marker(run_a, None)
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        self.assertFalse(ev[-1]["markers"][0]["auto_release"])

    # ------------------------------------------------------------------ 续接复核

    def test_resume_refuses_when_project_replaced(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        keep = os.path.join(self.tmp, "keep")
        os.mkdir(keep)
        os.rename(self.project, os.path.join(self.tmp, "moved"))
        os.mkdir(self.project)                          # 同一路径换成了另一个目录
        before = self.calls()
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)
        self.assertEqual(self.calls(), before)
        self.assertEqual(len(self.meta(run_id)["rounds"]), 1)

    def test_resume_accepts_alias_of_same_project(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        link = os.path.join(self.tmp, "alias")
        os.symlink(self.project, link)
        rc, ev = self.impl_resume(run_id, "--project", link)
        self.assertEqual(rc, 0, ev)
        rc, ev = self.impl_resume(run_id, "--project", self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (3, "project_mismatch"), ev)

    def test_legacy_implement_run_registers_scope_on_resume(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]

        def strip(meta):
            meta.pop("write_scope")
            for r in meta["rounds"]:
                r.pop("write_scope", None)
        self.edit_meta(run_id, strip)
        rc, ev = self.impl_resume(run_id)
        self.assertEqual(rc, 0, ev)
        meta = self.meta(run_id)
        self.assertEqual(meta["write_scope"]["registered_at"], "resume")
        self.assertEqual(meta["write_scope"]["project"]["ino"], os.stat(self.project).st_ino)
        self.assertIn("write_scope", meta["rounds"][1])

    def test_legacy_run_with_now_forbidden_project_cannot_resume(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        home = os.path.realpath(self.project)

        def strip(meta):
            meta.pop("write_scope")
        self.edit_meta(run_id, strip)
        rc, ev = self.cli("resume", "--host", "claude", "--run", run_id, "--request-file", self.req,
                          "--host-session", "a", env={"HOME": home})   # 现在它成了“主目录”
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)

    # ------------------------------------------------------------------ identity

    def test_unknown_host_named_like_worker_is_self_dispatch(self):
        rc, ev = self.cli("setup", "--non-interactive", "--force", "--workers", "deepseek",
                          "--bin", f"deepseek={FAKE}")
        self.assertEqual(rc, 0, ev)
        for host in ("deepseek", "dsh"):
            rc, ev = self.cli("send", "--host", host, "--worker", "deepseek", "--project", self.project,
                              "--request-file", self.req, "--host-session", "s1")
            self.assertEqual((rc, ev[-1]["code"]), (2, "self_dispatch"), (host, ev))


if __name__ == "__main__":
    unittest.main()
