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
        rdir = os.path.join(self.tmp, "rounds", "01")
        os.makedirs(rdir)
        path = write_scope.make_round_tmp(rdir, self.tmp)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
        os.chmod(path, 0o777)
        write_scope.make_round_tmp(rdir, self.tmp)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)


class WriteScopeMacTopology(unittest.TestCase):
    """真实的 macOS 路径拓扑（只读）：系统数据卷 firmlink 不能绕过“包含主目录 / 数据目录”的规则。"""

    @unittest.skipUnless(os.path.isdir("/System/Volumes/Data/Users"), "需要 macOS 系统数据卷")
    def test_data_volume_aliases_refused(self):
        data = tempfile.mkdtemp(prefix="ab-p3m-")
        self.addCleanup(shutil.rmtree, data, True)
        home = os.path.realpath(os.path.expanduser("~"))
        for path in ("/System", "/System/Volumes", "/System/Volumes/Data", "/System/Volumes/Data/Users",
                     "/System/Volumes/Data" + home, "/System/Volumes/Data" + os.path.realpath(data)):
            with self.assertRaises(BridgeError, msg=path) as cm:
                write_scope.check_project(path, data)
            self.assertEqual(cm.exception.code, "project_not_allowed", path)


class WriteScopeNestedFirmlink(unittest.TestCase):
    """嵌套 firmlink：/System/Library/AssetsV2 与数据卷下的同名目录是同一目录，但两边的 /System/Library 不是。"""
    SYS = "/System/Library"
    DATA_SYS = "/System/Volumes/Data/System/Library"

    def setUp(self):
        sub = os.path.join(self.SYS, "AssetsV2")
        try:
            same_sub = write_scope.dir_identity(sub) == write_scope.dir_identity(os.path.join(self.DATA_SYS, "AssetsV2"))
            diff_parent = write_scope.dir_identity(self.SYS) != write_scope.dir_identity(self.DATA_SYS)
        except OSError:
            self.skipTest("没有这个 macOS 路径拓扑")
        if not (same_sub and diff_parent):
            self.skipTest("没有嵌套 firmlink")

    def test_same_name_different_dir_is_not_an_alias(self):
        self.assertEqual(write_scope._aliases(self.SYS), [self.SYS])

    def test_lowercase_data_volume_prefix_still_detected(self):
        data = "/system/volumes/data/System/Library/AssetsV2"
        if not os.path.isdir(data):
            self.skipTest("文件系统大小写敏感")
        with self.assertRaises(BridgeError) as cm:     # /System/Library 经 firmlink 包含这个数据目录
            write_scope.check_project(self.SYS, data)
        self.assertEqual(cm.exception.code, "project_not_allowed")

    def test_project_inside_data_dir_through_nested_firmlink_refused(self):
        with self.assertRaises(BridgeError) as cm:
            write_scope.check_project(os.path.join(self.SYS, "AssetsV2"), self.DATA_SYS)
        self.assertEqual(cm.exception.code, "project_not_allowed")


class WriteScopeEdges(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ab-p3e-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_account_home_protected_even_when_HOME_differs(self):
        import pwd
        account_home = pwd.getpwuid(os.getuid()).pw_dir
        fake_home = os.path.join(self.tmp, "fake-home")
        os.mkdir(fake_home)
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            for path in (account_home, fake_home):
                with self.assertRaises(BridgeError, msg=path) as cm:
                    write_scope.check_project(path, os.path.join(self.tmp, "data"))
                self.assertEqual(cm.exception.code, "project_not_allowed", path)

    def test_fifo_is_refused_without_blocking(self):
        fifo = os.path.join(self.tmp, "pipe")
        os.mkfifo(fifo)
        old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("blocked")))
        signal.alarm(5)
        try:
            with self.assertRaises(BridgeError) as cm:
                write_scope.check_project(fifo, os.path.join(self.tmp, "data"))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertEqual(cm.exception.code, "project_missing")

    def test_round_tmp_symlink_refused_and_target_untouched(self):
        target = os.path.join(self.tmp, "target")
        os.mkdir(target, 0o755)
        os.chmod(target, 0o755)
        rdir = os.path.join(self.tmp, "round")
        os.mkdir(rdir)
        os.symlink(target, os.path.join(rdir, "tmp"))
        with self.assertRaises(BridgeError) as cm:
            write_scope.make_round_tmp(rdir, self.tmp)
        self.assertEqual(cm.exception.code, "data_corrupt")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o755)

    def test_round_dir_symlinked_outside_run_refused(self):
        run = os.path.join(self.tmp, "run")
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(run, "rounds"))
        os.mkdir(outside)
        os.symlink(outside, os.path.join(run, "rounds", "02"))
        with self.assertRaises(BridgeError) as cm:
            write_scope.make_round_tmp(os.path.join(run, "rounds", "02"), run)
        self.assertEqual(cm.exception.code, "data_corrupt")
        self.assertEqual(os.listdir(outside), [])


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
        state_root = os.path.join(os.path.realpath(self.data), "agent-state", "opencode")
        self.assertEqual((scope["project"], scope["state"]),          # opencode：专用状态根下的两个可写叶子
                         (real, [os.path.join(state_root, "db"), os.path.join(state_root, "data", "opencode", "log")]))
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

    def test_crashed_implement_marker_never_auto_releases(self):
        """桥接进程崩溃留下的写入标记：进程组没了也不自动解除（逃出进程组的子进程可能还在写），只能 release。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        self.assertEqual(rc, 0, ev)
        run_a = ev[-1]["run_id"]
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            self._plant_marker(run_a, live.pid)
            rc, ev = self.impl("b", project=self.other_project())
            self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
            self.assertFalse(ev[-1]["markers"][0]["auto_release"])
        finally:
            live.kill()
            live.wait()
        self.script({"lines": oc_lines(IMPL_REPLY)})
        for _ in range(2):                              # 组已经没了：仍然拒绝，续接自己也一样
            rc, ev = self.impl("b", project=self.other_project())
            self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        rc, ev = self.impl_resume(run_a)
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        self.assertIn("cleanup_pending", self.meta(run_a)["rounds"][0])
        rc, ev = self.cli("release", "--run", run_a, "--marker", "abcd1234")
        self.assertEqual(rc, 0, ev)
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual(rc, 0, ev)

    def test_unreadable_run_record_blocks_implement_not_review(self):
        bad = os.path.join(self.data, "runs", "20260101-000000-broken-000000")
        os.makedirs(bad)
        with open(os.path.join(bad, "meta.json"), "w") as fh:
            fh.write("{ not json")
        self.script({"lines": oc_lines(IMPL_REPLY)})
        before = self.calls()
        rc, ev = self.impl("a")
        self.assertEqual((rc, ev[-1]["code"]), (3, "implement_state_unverified"), ev)
        self.assertEqual(ev[-1]["unreadable"][0]["run_id"], os.path.basename(bad))
        self.assertEqual(self.calls(), before)
        self.script(CODEX_OK)
        rc, ev = self.send(session="r")
        self.assertEqual(rc, 0, ev)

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

        def strip(meta):                   # 去掉项目范围；专用状态目录的登记保留（会话在那里）
            meta["write_scope"] = {"state_root": meta["write_scope"]["state_root"]}
            for r in meta["rounds"]:
                r.pop("write_scope", None)
        self.edit_meta(run_id, strip)
        rc, ev = self.impl_resume(run_id)
        self.assertEqual(rc, 0, ev)
        meta = self.meta(run_id)
        self.assertEqual(meta["write_scope"]["registered_at"], "resume")
        self.assertEqual(meta["write_scope"]["project"]["ino"], os.stat(self.project).st_ino)
        self.assertIn("write_scope", meta["rounds"][1])

    def test_run_without_registered_state_root_needs_new_run(self):
        """会话不在专用状态目录里的旧写入 run（0.4.0 时 opencode 用的是用户自己的数据库）：改绑定之前请用户确认新开。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        self.edit_meta(run_id, lambda m: m.pop("write_scope"))
        before = self.calls()
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "session_state_unavailable"), ev)
        self.assertEqual(self.calls(), before)
        self.assertEqual(len(self.meta(run_id)["rounds"]), 1)
        self.assertNotIn("write_scope", self.meta(run_id))

    def test_state_root_replaced_between_rounds_refuses(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        self.edit_meta(run_id, lambda m: m["write_scope"]["state_root"].update(ino=1))
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)

    def test_replaced_state_root_detected_before_any_preparation(self):
        """专用状态根被换成另一个（已登录的）目录：在任何准备动作之前拒绝，新目录里什么都没建。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        root = os.path.join(self.data, "agent-state", "opencode")
        os.rename(root, root + ".old")
        os.makedirs(os.path.join(root, "data", "opencode"))
        shutil.copy(os.path.join(root + ".old", "data", "opencode", "auth.json"),
                    os.path.join(root, "data", "opencode", "auth.json"))
        before = sorted(os.listdir(root))
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)
        self.assertEqual(sorted(os.listdir(root)), before)     # 没建 db/、cache/ 等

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

    def test_resume_refuses_when_project_moved_away(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        os.rename(self.project, os.path.join(self.tmp, "moved"))
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)
        self.assertEqual(ev[-1]["reason"], "project_missing")

    def test_legacy_symlink_project_is_normalized_and_pinned(self):
        """旧 run 的 project_dir 是指向 B 的链接：续接时登记并改用 B；之后链接改指 C，仍在 B 里工作。"""
        b = os.path.realpath(self.project)
        c = self.other_project()
        link = os.path.join(self.tmp, "link")
        os.symlink(b, link)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]

        def legacy(meta):
            meta["write_scope"] = {"state_root": meta["write_scope"]["state_root"]}
            meta["project_dir"] = link
        self.edit_meta(run_id, legacy)
        rc, ev = self.impl_resume(run_id)
        self.assertEqual(rc, 0, ev)
        meta = self.meta(run_id)
        self.assertEqual((meta["project_dir"], meta["write_scope"]["project"]["path"]), (b, b))
        os.unlink(link)
        os.symlink(c, link)
        rc, ev = self.impl_resume(run_id)
        self.assertEqual(rc, 0, ev)
        self.assertEqual(self.meta(run_id)["rounds"][-1]["write_scope"]["project"], b)

    def test_registered_scope_must_match_project_dir(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        other = os.path.realpath(self.other_project())
        self.edit_meta(run_id, lambda m: m.update(project_dir=other))
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)

    def test_project_replaced_between_commit_and_launch_does_not_start_worker(self):
        """派发登记之后、启动之前目录被换掉（这里在做快照时替换）：不启动执行方，本轮记为失败。"""
        from agent_bridge import cli, core
        self.script({"lines": oc_lines(IMPL_REPLY)})
        real_snapshot = core._snapshot
        project = self.project

        def swap_then_snapshot(root):
            if not getattr(swap_then_snapshot, "done", False):
                swap_then_snapshot.done = True
                os.rename(project, project + "-old")
                os.mkdir(project)
            return real_snapshot(root)

        out = []
        env_backup = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        try:
            with mock.patch.object(core, "_snapshot", side_effect=swap_then_snapshot), \
                    mock.patch("agent_bridge.core.emit", side_effect=out.append):
                rc = cli.main(["send", "--host", "claude", "--worker", "oc", "--task", "implement",
                               "--project", project, "--request-file", self.req, "--host-session", "a"])
        finally:
            os.environ.clear()
            os.environ.update(env_backup)
        self.assertEqual(rc, 1, out)
        final = out[-1]
        self.assertEqual((final["status"], final["error"]["code"]), ("failed", "write_scope_changed"), final)
        self.assertEqual(self.calls(), 0)
        rnd = self.meta(final["run_id"])["rounds"][0]
        self.assertNotIn("cleanup_pending", rnd)
        self.assertEqual(rnd["status"], "failed")

    def test_duplicate_project_rejected(self):
        before = self.calls()
        rc, ev = self.cli("send", "--host", "claude", "--worker", "oc", "--task", "implement",
                          "--project", self.project, "--project", self.other_project(),
                          "--request-file", self.req, "--host-session", "a")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"), ev)
        rc, ev = self.cli("resume", "--host", "claude", "--run", "x", "--project", self.project,
                          "--project", self.project, "--request-file", self.req)
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"), ev)
        self.assertEqual(self.calls(), before)

    @unittest.skipUnless(sys.platform == "darwin", "大小写别名只在 macOS 上测")
    def test_list_finds_run_by_case_alias(self):
        alias = self.project.upper()
        if not os.path.isdir(alias):
            self.skipTest("文件系统大小写敏感")
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a", project=alias)
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        self.assertNotEqual(self.meta(run_id)["project_dir"], os.path.realpath(alias))   # 记录的是真实大小写
        rc, ev = self.cli("list", "--project", alias)
        self.assertEqual([r["run_id"] for r in ev[-1]["runs"]], [run_id], ev)

    # --- 第 2 轮审查补充 ---

    def _plant_run_dir(self, meta_text):
        d = os.path.join(self.data, "runs", "20260101-000000-x-%06d" % len(os.listdir(os.path.join(self.data, "runs"))))
        os.makedirs(os.path.join(d, "rounds", "01"))
        if meta_text is not None:
            with open(os.path.join(d, "meta.json"), "w") as fh:
                fh.write(meta_text)
        return d

    def test_run_with_traces_but_missing_or_empty_meta_blocks_implement(self):
        self.script(CODEX_OK)
        rc, ev = self.send()                       # 先让 runs/ 存在
        self.assertEqual(rc, 0, ev)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        for text in (None, "null", "{}"):
            d = self._plant_run_dir(text)
            rc, ev = self.impl("a")
            self.assertEqual((rc, ev[-1]["code"]), (3, "implement_state_unverified"), (text, ev))
            self.assertIn(os.path.basename(d), [u["run_id"] for u in ev[-1]["unreadable"]])
            shutil.rmtree(d)
        # 刚建好、还没有轮次的 run 目录不拦
        os.makedirs(os.path.join(self.data, "runs", "20260101-000000-fresh-000000"))
        rc, ev = self.impl("a")
        self.assertEqual(rc, 0, ev)

    def test_explicit_project_compared_with_final_scope(self):
        """旧 run 的链接在派发前改指别处：显式 --project 指原目录时，按持锁后取得的最终范围比较 → 拒绝。"""
        b = os.path.realpath(self.project)
        c = os.path.realpath(self.other_project())
        link = os.path.join(self.tmp, "link")
        os.symlink(b, link)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]

        def legacy(meta):
            meta["write_scope"] = {"state_root": meta["write_scope"]["state_root"]}
            meta["project_dir"] = link
        self.edit_meta(run_id, legacy)
        os.unlink(link)
        os.symlink(c, link)
        before = self.calls()
        rc, ev = self.impl_resume(run_id, "--project", b)
        self.assertEqual((rc, ev[-1]["code"]), (3, "project_mismatch"), ev)
        self.assertEqual(self.calls(), before)
        self.assertNotIn("project", self.meta(run_id)["write_scope"])   # 被拒时没有登记项目范围

    def test_explicit_original_project_after_move_reports_scope_changed(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        os.rename(self.project, os.path.join(self.tmp, "moved"))
        rc, ev = self.impl_resume(run_id, "--project", self.project)
        self.assertEqual((rc, ev[-1]["code"]), (3, "write_scope_changed"), ev)

    def _inproc(self, argv, patches):
        from agent_bridge import cli
        out = []
        env_backup = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        try:
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                stack.enter_context(mock.patch("agent_bridge.core.emit", side_effect=out.append))
                rc = cli.main(argv)
        finally:
            os.environ.clear()
            os.environ.update(env_backup)
        return rc, out

    def test_project_replaced_during_adapter_preparation_does_not_start_worker(self):
        """在 adapter 准备启动环境时替换目录（复核之后、Popen 之前的最后一段）：仍然不启动。"""
        from agent_bridge.adapters import opencode
        self.script({"lines": oc_lines(IMPL_REPLY)})
        real_env = opencode.OpenCodeAdapter.env
        project = self.project

        with open(os.path.join(project, "original.txt"), "w") as fh:
            fh.write("x")

        def swap_env(adapter):
            os.rename(project, project + "-old")
            os.mkdir(project)
            with open(os.path.join(project, "replacement.txt"), "w") as fh:
                fh.write("y")
            return real_env(adapter)

        rc, out = self._inproc(["send", "--host", "claude", "--worker", "oc", "--task", "implement", "--project",
                                project, "--request-file", self.req, "--host-session", "a"],
                               [mock.patch.object(opencode.OpenCodeAdapter, "env", swap_env)])
        self.assertEqual(rc, 1, out)
        final = out[-1]
        self.assertEqual((final["status"], final["error"]["code"]), ("failed", "write_scope_changed"), final)
        self.assertEqual(self.calls(), 0)
        rnd = self.meta(final["run_id"])["rounds"][0]
        self.assertNotIn("cleanup_pending", rnd)
        self.assertNotIn("changes", final)             # 没启动：不拿替代目录做“改动后”快照
        self.assertNotIn("changes", rnd)

    def test_marker_with_missing_task_blocks_implement(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_a = ev[-1]["run_id"]
        self._plant_marker(run_a, None)
        self.edit_meta(run_a, lambda m: m.pop("task"))
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (3, "implement_state_unverified"), ev)
        self.assertEqual([u["run_id"] for u in ev[-1]["unreadable"]], [run_a])

    def test_malformed_records_refused_without_traceback(self):
        """结构不对的记录（rounds 里有 null、标记是字符串、task 是列表）：返回 implement_state_unverified，不崩溃。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_a = ev[-1]["run_id"]
        good = self.meta(run_a)
        bad_variants = (
            lambda m: m.update(rounds=[None]),
            lambda m: m["rounds"][0].update(cleanup_pending="abc"),
            lambda m: (m["rounds"][0].update(cleanup_pending={"id": "x", "pgid": None}), m.update(task=[])),
        )
        for make_bad in bad_variants:
            meta = json.loads(json.dumps(good))
            make_bad(meta)
            self.edit_meta(run_a, lambda m, meta=meta: (m.clear(), m.update(meta)))
            rc, ev = self.impl("b", project=self.other_project())
            self.assertEqual((rc, ev[-1]["code"]), (3, "implement_state_unverified"), ev)
            self.assertEqual([u["run_id"] for u in ev[-1]["unreadable"]], [run_a])
            self.script(CODEX_OK)
            rc, ev = self.send("--new", session="r")   # 只读审核（含同项目清理提示）也不崩
            self.assertEqual(rc, 0, ev)
            self.script({"lines": oc_lines(IMPL_REPLY)})

    @unittest.skipUnless(sys.platform == "darwin", "大小写别名只在 macOS 上测")
    def test_recent_runs_matches_legacy_case_alias(self):
        alias = self.project.upper()
        if not os.path.isdir(alias):
            self.skipTest("文件系统大小写敏感")
        path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["recent_hours"] = 12
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_a = ev[-1]["run_id"]
        self.edit_meta(run_a, lambda m: m.update(project_dir=os.path.realpath(alias)))   # 旧版存的大小写别名
        rc, ev = self.impl("b")
        self.assertEqual((rc, ev[-1]["code"]), (3, "recent_runs"), ev)
        self.assertEqual([r["run_id"] for r in ev[-1]["runs"]], [run_a])

    def test_rounds_dir_symlinked_outside_creates_nothing_there(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        outside = os.path.join(self.tmp, "outside")
        rounds = os.path.join(self.data, "runs", run_id, "rounds")
        shutil.move(rounds, outside)                   # rounds/ 换成指向外面的链接（外面还没有 02）
        os.symlink(outside, rounds)
        before_listing = sorted(os.listdir(outside))
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        self.assertEqual(sorted(os.listdir(outside)), before_listing)

    def test_round_dir_symlink_refuses_resume_before_dispatch(self):
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        run_id = ev[-1]["run_id"]
        outside = os.path.join(self.tmp, "outside")
        os.mkdir(outside)
        rounds = os.path.join(self.data, "runs", run_id, "rounds")
        nxt = sorted(os.listdir(rounds))[-1]
        os.symlink(outside, os.path.join(rounds, "%02d" % (int(nxt) + 1)))
        before = self.calls()
        rc, ev = self.impl_resume(run_id)
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(self.calls(), before)

    def test_real_terminal_write_failure_leaves_blocking_marker(self):
        """实际派发：执行方跑完后终态写不进去 → 磁盘上留着清理标记，跨项目写入被拦，直到 release。"""
        from agent_bridge import core
        self.script({"lines": oc_lines(IMPL_REPLY)})
        real_save = core.mailbox.save_meta

        def save(run_dir, meta):
            rnd = (meta.get("rounds") or [{}])[-1]
            if rnd.get("status") not in (None, "preparing", "running"):
                raise core.StorageError("data_io_failed", "模拟磁盘满")
            return real_save(run_dir, meta)

        rc, out = self._inproc(["send", "--host", "claude", "--worker", "oc", "--task", "implement", "--project",
                                self.project, "--request-file", self.req, "--host-session", "a"],
                               [mock.patch.object(core.mailbox, "save_meta", side_effect=save)])
        self.assertEqual(rc, 1, out)
        run_a = out[-1]["run_id"]
        marker = self.meta(run_a)["rounds"][0]["cleanup_pending"]
        self.assertTrue(marker["pgid"])
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        self.assertFalse(ev[-1]["markers"][0]["auto_release"])
        rc, ev = self.cli("release", "--run", run_a, "--marker", marker["id"])
        self.assertEqual(rc, 0, ev)
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual(rc, 0, ev)

    def test_real_bridge_crash_leaves_blocking_marker(self):
        """实际派发中桥接进程被 SIGKILL：执行方进程组随后也停了，标记仍拦住跨项目写入，直到 release。"""
        first, accepted = self.hold_implement(self.project)
        run_a = accepted["run_id"]
        deadline = time.monotonic() + 10
        while not (self.meta(run_a)["rounds"][0].get("cleanup_pending") or {}).get("pgid"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        marker = self.meta(run_a)["rounds"][0]["cleanup_pending"]
        first.kill()
        first.wait(timeout=30)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(marker["pgid"], signal.SIGKILL)
        time.sleep(0.3)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual((rc, ev[-1]["code"]), (3, "cleanup_unconfirmed"), ev)
        rc, ev = self.cli("release", "--run", run_a, "--marker", marker["id"])
        self.assertEqual(rc, 0, ev)
        rc, ev = self.impl("b", project=self.other_project())
        self.assertEqual(rc, 0, ev)

    # ------------------------------------------------------------------ 0.5.0 记录格式回归

    def _frozen_050_meta(self, run_id):
        """把固定样例里的占位符换成这个测试环境的真实值（run 目录、项目和专用状态目录的身份）。"""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "records", "0.5.0",
                            "opencode-implement-meta.json")
        with open(path, encoding="utf-8") as fh:
            sample = json.load(fh)
        sample.pop("_comment")
        data = os.path.realpath(self.data)
        project = os.path.realpath(self.project)
        state = os.path.join(data, "agent-state", "opencode")
        live = self.meta(run_id)
        strings = {"{project}": project, "{data}": data, "{run_dir}": os.path.join(data, "runs", run_id),
                   "{run_id}": run_id, "{worker}": live["worker"], "{session}": "a",
                   "{native_session}": live["native_session_id"]}
        ints = {"{project_dev}": os.stat(project).st_dev, "{project_ino}": os.stat(project).st_ino,
                "{state_dev}": os.stat(state).st_dev, "{state_ino}": os.stat(state).st_ino}

        def fill(x):
            if isinstance(x, dict):
                return {k: fill(v) for k, v in x.items()}
            if isinstance(x, list):
                return [fill(v) for v in x]
            if isinstance(x, str):
                if x in ints:
                    return ints[x]
                for k, v in strings.items():
                    x = x.replace(k, v)
            return x
        return fill(sample)

    def test_frozen_050_record_still_readable_and_resumable(self):
        """0.5.0 写出的写入 run 记录（固定样例）：以后的版本仍能 show / list / find，并能续接同一个会话。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        frozen = self._frozen_050_meta(run_id)
        self.edit_meta(run_id, lambda m: (m.clear(), m.update(frozen)))
        rc, ev = self.cli("show", "--run", run_id, "--json")
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["meta"]["write_scope"], frozen["write_scope"])
        rc, ev = self.cli("list")
        self.assertEqual(rc, 0, ev)
        self.assertIn(run_id, json.dumps(ev, ensure_ascii=False))
        rc, ev = self.cli("find", "--host", "claude", "--host-session", "a")
        self.assertEqual((rc, ev[-1]["run_id"]), (0, run_id), ev)
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl_resume(run_id)
        self.assertEqual(rc, 0, ev)
        meta = self.meta(run_id)
        self.assertEqual(len(meta["rounds"]), 2)
        self.assertEqual(meta["native_session_id"], frozen["native_session_id"])
        self.assertEqual(meta["write_scope"]["project"], frozen["write_scope"]["project"])
        self.assertEqual(meta["write_scope"]["state_root"], frozen["write_scope"]["state_root"])

    def test_current_record_keeps_050_fields(self):
        """新写出的写入 run 记录至少包含 0.5.0 样例里的全部字段（只追加，不改名、不删）。"""
        self.script({"lines": oc_lines(IMPL_REPLY)})
        rc, ev = self.impl("a")
        self.assertEqual(rc, 0, ev)
        run_id = ev[-1]["run_id"]
        frozen, live = self._frozen_050_meta(run_id), self.meta(run_id)

        def keys(x, prefix=""):
            out = set()
            if isinstance(x, dict):
                for k, v in x.items():
                    out.add(prefix + k)
                    out |= keys(v, prefix + k + ".")
            return out
        # 每轮的 write_guard / git_metadata 内容随保护后端不同（测试里是直通后端），只比顶层和每轮的键
        skip = ("rounds", "write_scope.")
        want = {k for k in keys(frozen) if not k.startswith(skip)} | {"rounds"}
        self.assertLessEqual(want, keys(live))
        self.assertLessEqual(set(frozen["write_scope"]["project"]), set(live["write_scope"]["project"]))
        self.assertLessEqual(set(frozen["write_scope"]["state_root"]), set(live["write_scope"]["state_root"]))
        self.assertLessEqual(set(frozen["rounds"][0]), set(live["rounds"][0]))
        self.assertLessEqual(set(frozen["rounds"][0]["write_scope"]), set(live["rounds"][0]["write_scope"]))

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
