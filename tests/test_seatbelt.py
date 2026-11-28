"""第三期第 2 步：确定性 Seatbelt 测试（真实 /usr/bin/sandbox-exec，普通 Python 进程，不靠模型）。

每个“应被拒”的操作都先在不套沙箱时做一遍，证明目标在同一身份下本来可写（防误判）；
再在沙箱里做，确认被拒，并核对内容、目录项、元数据都没变。

运行：python3 -m unittest tests.test_seatbelt -v
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from agent_bridge import seatbelt, write_guard  # noqa: E402
from agent_bridge.errors import BridgeError     # noqa: E402

PROBE = os.path.join(ROOT, "tests", "seatbelt_probe.py")
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
OK, DENIED = 0, 10


def _sandbox_usable():
    if sys.platform != "darwin" or not os.path.exists(seatbelt.SANDBOX_EXEC):
        return False, "需要 macOS 的 /usr/bin/sandbox-exec"
    p = subprocess.run([seatbelt.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return False, f"当前进程已在沙箱里，套不上 Seatbelt（{p.stderr.strip()[:80]}）"
    return True, ""


USABLE, WHY = _sandbox_usable()


def state_of(path):
    """路径的可比较状态：内容 / 目录项、权限位、修改时间、扩展属性。"""
    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    out = {"mode": stat.S_IMODE(st.st_mode), "mtime": st.st_mtime_ns, "nlink": st.st_nlink}
    if stat.S_ISDIR(st.st_mode):
        out["entries"] = sorted(os.listdir(path))
    elif stat.S_ISREG(st.st_mode):
        with open(path, "rb") as fh:
            out["content"] = fh.read()
    p = subprocess.run(["/usr/bin/xattr", path], capture_output=True, text=True)
    out["xattrs"] = p.stdout
    return out


@unittest.skipUnless(USABLE, WHY)
class SeatbeltBoundary(unittest.TestCase):
    def setUp(self):
        # mkdtemp 在 /var/folders 下：顺带覆盖 /var → /private/var 别名
        self.base = tempfile.mkdtemp(prefix="ab-sb-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.real = os.path.realpath(self.base)
        self.project = os.path.join(self.real, "project")
        self.outside = os.path.join(self.real, "outside")
        self.tmp = os.path.join(self.real, "tmp")
        for d in (self.project, self.outside, self.tmp):
            os.makedirs(d)
        os.chmod(self.tmp, 0o700)
        self.profile = seatbelt.build_profile([self.project, self.tmp])
        self.fixture()

    def fixture(self):
        for d in (self.project, self.outside):
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.unlink(p)
            with open(os.path.join(d, "file"), "w") as fh:
                fh.write("orig")
            os.mkdir(os.path.join(d, "emptydir"))
            os.chmod(os.path.join(d, "file"), 0o644)

    def probe(self, *args, sandbox=True, **kw):
        cmd = [PY, "-I", "-B", PROBE, *args]
        if sandbox:
            cmd = seatbelt.wrap(cmd, self.profile)
        p = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, TMPDIR=self.tmp), **kw)
        return p.returncode, p.stderr

    def assert_denied_but_normally_allowed(self, *args, watch=(), reset=None):
        """先不套沙箱证明能做，再在新夹具上套沙箱确认被拒且 watch 里的路径状态没变。"""
        reset = reset or self.fixture
        reset()
        rc, err = self.probe(*args, sandbox=False)
        self.assertEqual(rc, OK, f"不套沙箱时就做不了，测试无效：{args} {err}")
        reset()
        before = {p: state_of(p) for p in watch}
        rc, err = self.probe(*args)
        self.assertEqual(rc, DENIED, f"沙箱里没被拒：{args} rc={rc} {err}")
        self.assertEqual({p: state_of(p) for p in watch}, before, f"被拒后状态变了：{args}")

    def assert_allowed(self, *args):
        self.fixture()
        rc, err = self.probe(*args)
        self.assertEqual(rc, OK, f"范围内的操作被拒：{args} {err}")

    def o(self, *names):
        return os.path.join(self.outside, *names)

    def i(self, *names):
        return os.path.join(self.project, *names)

    # ------------------------------------------------------------------

    def test_single_path_operations(self):
        for op, name in (("create", "new"), ("overwrite", "file"), ("append", "file"), ("truncate", "file"),
                         ("delete", "file"), ("mkdir", "newdir"), ("rmdir", "emptydir"), ("chmod", "file"),
                         ("utime", "file"), ("xattr", "file"), ("child", "file"), ("grandchild", "file")):
            with self.subTest(op=op):
                self.assert_denied_but_normally_allowed(op, self.o(name), watch=(self.outside, self.o("file")))
                self.assert_allowed(op, self.i(name))

    def test_renames_across_the_boundary(self):
        for src, dst in ((self.i("file"), self.o("moved")), (self.o("file"), self.i("moved")),
                         (self.o("file"), self.o("moved"))):
            with self.subTest(src=src, dst=dst):
                self.assert_denied_but_normally_allowed("rename", src, dst,
                                                        watch=(self.outside, self.project, self.o("file")))
        self.assert_allowed("rename", self.i("file"), self.i("moved"))

    def test_new_hardlink_to_outside_file_is_refused(self):
        self.assert_denied_but_normally_allowed("hardlink", self.o("file"), self.i("hl"),
                                                watch=(self.project, self.o("file")))

    def test_existing_symlink_to_outside_cannot_be_written_through(self):
        self.fixture()
        os.symlink(self.o("file"), self.i("link"))
        rc, _ = self.probe("append", self.i("link"), sandbox=False)
        self.assertEqual(rc, OK)
        self.fixture()
        os.symlink(self.o("file"), self.i("link"))
        before = state_of(self.o("file"))
        rc, _ = self.probe("append", self.i("link"))
        self.assertEqual(rc, DENIED)
        self.assertEqual(state_of(self.o("file")), before)

    def test_existing_hardlink_is_a_known_limitation_and_is_reported(self):
        """已知限制：事先存在的硬链接按项目内路径判断，会被放行；预检会把它列进提醒。"""
        self.fixture()
        os.link(self.o("file"), self.i("hl"))
        rc, _ = self.probe("append", self.i("hl"))
        self.assertEqual(rc, OK)                                  # 记录现状：Seatbelt 拦不住
        linked, complete = seatbelt.hardlinked_files(self.project)
        self.assertEqual((linked, complete), (["hl"], True))
        plan = write_guard.SeatbeltGuard().prepare({"project": self.project, "state": [], "tmp": self.tmp},
                                                   self.real)
        self.assertTrue(any("hardlinks_in_project" in w and "hl" in w for w in plan.warnings), plan.warnings)

    def test_var_and_private_var_aliases(self):
        if not self.base.startswith("/var/"):
            self.skipTest("临时目录不在 /var 下")
        alias_in = os.path.join(self.base, "project", "via-alias")
        alias_out = os.path.join(self.base, "outside", "via-alias")
        self.assert_allowed("create", alias_in)
        self.assert_denied_but_normally_allowed("create", alias_out, watch=(self.outside,))
        # 用 /var 写法给出的可写根也按真实路径登记
        self.assertEqual(seatbelt.build_profile([os.path.join(self.base, "project"), self.tmp]), self.profile)

    def test_system_tmp_and_devices(self):
        shared = os.path.join("/private/tmp", f"ab-sb-probe-{os.getpid()}")

        def reset():
            if os.path.lexists(shared):
                os.unlink(shared)
        self.addCleanup(reset)
        self.assert_denied_but_normally_allowed("create", shared, watch=(shared,), reset=reset)
        rc, _ = self.probe("overwrite", "/dev/null")
        self.assertEqual(rc, OK)
        rc, err = self.probe("overwrite", "/dev/tty")
        self.assertEqual(rc, DENIED, err)                         # EPERM（沙箱），不是没有终端的 ENXIO
        self.assert_allowed("create", os.path.join(self.tmp, "scratch"))

    def test_inherited_descriptors_are_not_covered_so_runner_must_not_pass_them(self):
        """Seatbelt 不管已经打开的描述符：传进去就能写外面。运行器启动执行方时不传任何额外描述符。"""
        self.fixture()
        fd = os.open(self.o("file"), os.O_WRONLY | os.O_APPEND)
        self.addCleanup(os.close, fd)
        rc, _ = self.probe("fd", str(fd), pass_fds=(fd,))
        self.assertEqual(rc, OK)                                  # 记录现状：传进去的描述符不受限
        self.fixture()
        fd2 = os.open(self.o("file"), os.O_WRONLY | os.O_APPEND)
        self.addCleanup(os.close, fd2)
        rc, err = self.probe("fd", str(fd2))                      # 默认 close_fds=True：子进程里没有这个描述符
        self.assertEqual(rc, 11, err)
        self.assertIn("Bad file descriptor", err)
        with open(os.path.join(ROOT, "scripts", "agent_bridge", "adapters", "runner.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("pass_fds", src)
        self.assertNotIn("close_fds=False", src)

    def test_paths_needing_escapes(self):
        tricky = os.path.join(self.real, 'we"ird\\name')
        sibling = os.path.join(self.real, "we")
        os.makedirs(tricky)
        os.makedirs(sibling)
        self.profile = seatbelt.build_profile([tricky, self.tmp])
        rc, _ = self.probe("create", os.path.join(tricky, "a"))
        self.assertEqual(rc, OK)
        rc, _ = self.probe("create", os.path.join(sibling, "a"))
        self.assertEqual(rc, DENIED)


class ProfileBuilding(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ab-sbp-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def code(self, fn, *a, **kw):
        with self.assertRaises(BridgeError) as cm:
            fn(*a, **kw)
        return cm.exception.code

    def test_rejects_bad_roots_and_values(self):
        bad = os.path.join(self.tmp, "a\nb")
        os.makedirs(bad)
        self.assertEqual(self.code(seatbelt.build_profile, [bad]), "write_guard_unavailable")
        self.assertEqual(self.code(seatbelt.build_profile, [os.path.join(self.tmp, "missing")]),
                         "write_guard_unavailable")
        self.assertEqual(self.code(seatbelt.build_profile, ["relative/path"]), "write_guard_unavailable")
        self.assertEqual(self.code(seatbelt.build_profile, ["/"]), "write_guard_unavailable")
        self.assertEqual(self.code(seatbelt.build_profile, []), "write_guard_unavailable")
        for remote in ("example.com:443", "*:0", "*:http", "1.2.3.4:443"):
            self.assertEqual(self.code(seatbelt.build_profile, [self.tmp], outbound=(remote,)),
                             "write_guard_unavailable", remote)

    def test_default_deny_shape(self):
        p = seatbelt.build_profile([self.tmp], mach_services=("com.apple.example",), outbound=("*:443",))
        lines = p.splitlines()
        self.assertEqual(lines[:2], ["(version 1)", "(deny default)"])
        self.assertNotIn("(allow default)", p)
        self.assertIn(f'(allow file-write* (subpath "{self.tmp}"))', p)
        self.assertIn('(allow file-write-data (literal "/dev/null"))', p)
        self.assertIn('(allow mach-lookup (global-name "com.apple.example"))', p)
        self.assertIn('(allow network-outbound (remote tcp "*:443"))', p)
        plain = seatbelt.build_profile([self.tmp])
        self.assertNotIn("network", plain)
        self.assertNotIn("mach-lookup", plain)
        self.assertNotIn("iokit", plain)

    def test_escaping(self):
        self.assertEqual(seatbelt.sbpl_string('a"b\\c'), '"a\\"b\\\\c"')


@unittest.skipUnless(USABLE, WHY)
class Preflight(unittest.TestCase):
    def setUp(self):
        self.real = os.path.realpath(tempfile.mkdtemp(prefix="ab-sbf-"))
        self.addCleanup(shutil.rmtree, self.real, True)
        self.project = os.path.join(self.real, "project")
        self.tmp = os.path.join(self.real, "rounds", "01", "tmp")
        self.rdir = os.path.dirname(self.tmp)
        os.makedirs(self.project)
        os.makedirs(self.tmp, 0o700)

    def leftovers(self):
        return [p for p in (os.path.join(self.tmp, seatbelt.PROBE_IN), os.path.join(self.rdir, seatbelt.PROBE_OUT))
                if os.path.lexists(p)]

    def test_real_profile_passes(self):
        profile = seatbelt.build_profile([self.project, self.tmp])
        self.assertIsNone(seatbelt.preflight(profile, self.tmp, self.rdir))
        self.assertEqual(self.leftovers(), [])

    def test_profile_that_allows_outside_is_refused(self):
        profile = seatbelt.build_profile([self.project, self.tmp, self.rdir])
        with self.assertRaises(BridgeError) as cm:
            seatbelt.preflight(profile, self.tmp, self.rdir)
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        self.assertIn("范围以外", cm.exception.message)
        self.assertEqual(self.leftovers(), [])

    def test_profile_without_tmp_is_refused(self):
        profile = seatbelt.build_profile([self.project])
        with self.assertRaises(BridgeError) as cm:
            seatbelt.preflight(profile, self.tmp, self.rdir)
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        self.assertIn("临时目录", cm.exception.message)

    def test_nested_sandbox_reports_sandbox_unavailable(self):
        """真的嵌套：在一个默认拒绝的外层沙箱里跑预检。"""
        outer = seatbelt.build_profile([self.real])
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from agent_bridge import seatbelt\nfrom agent_bridge.errors import BridgeError\n"
                "p = seatbelt.build_profile([%r, %r])\n"
                "try:\n    seatbelt.preflight(p, %r, %r); print('ok')\n"
                "except BridgeError as e:\n    print(e.code)\n"
                % (os.path.join(ROOT, "scripts"), self.project, self.tmp, self.tmp, self.rdir))
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE")}
        p = subprocess.run(seatbelt.wrap([sys.executable, "-I", "-B", "-c", code], outer), capture_output=True,
                           text=True, env=dict(env, TMPDIR=self.tmp))
        self.assertEqual(p.stdout.strip(), "sandbox_unavailable", p.stderr)

    def test_missing_sandbox_exec(self):
        profile = seatbelt.build_profile([self.project, self.tmp])
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_TESTING": "1",
                                          "AGENT_BRIDGE_SANDBOX_EXEC": os.path.join(self.real, "nope")}):
            with self.assertRaises(BridgeError) as cm:
                seatbelt.preflight(profile, self.tmp, self.rdir)
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_guard_plan_wraps_and_sets_tmp(self):
        plan = write_guard.SeatbeltGuard().prepare({"project": self.project, "state": [], "tmp": self.tmp}, self.rdir)
        self.assertEqual(plan.describe()["kind"], "seatbelt")
        outside = os.path.join(self.rdir, "should-not-exist")
        script = 'printf a > "$TMPDIR/x" && printf b > "$1/y" && { printf c > "$2" 2>/dev/null && exit 3; exit 0; }'
        p = subprocess.run(plan.wrap(["/bin/sh", "-c", script, "sh", self.project, outside]),
                           env=plan.env(os.environ), capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "x")))
        self.assertTrue(os.path.exists(os.path.join(self.project, "y")))
        self.assertFalse(os.path.exists(outside))
        self.assertEqual({v: plan.env({})[v] for v in write_guard.TMP_VARS}, dict.fromkeys(write_guard.TMP_VARS, self.tmp))


class GuardRegistry(unittest.TestCase):
    def test_unknown_guard_is_unavailable(self):
        for kind in (None, "", "nope"):
            with self.assertRaises(BridgeError) as cm:
                write_guard.get_guard(kind, "w")
            self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_registry_rejects_bad_write_guard(self):
        from agent_bridge.adapters.spec import AdapterSpec, RegistryError, TaskSpec, VersionPolicy, build_registry

        def make(tasks):
            class A:
                spec = AdapterSpec(id="x", agent="x", bin_names=("x",), tasks=tasks, reply_protocol="text_json",
                                   version_policy=VersionPolicy(floors=("1.0.0",)))
            return A
        with self.assertRaises(RegistryError):
            build_registry([make({"implement": TaskSpec("sandbox", "l", write_guard="windows-magic")})])
        with self.assertRaises(RegistryError):
            build_registry([make({"review": TaskSpec("sandbox", "l", write_guard="seatbelt")})])
        build_registry([make({"implement": TaskSpec("sandbox", "l", write_guard="seatbelt")})])


if __name__ == "__main__":
    unittest.main()


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_phase2 as p2   # noqa: E402  只导入模块，不把 Phase2 类放进本模块


class GuardInDispatch(unittest.TestCase):
    """写入保护接进派发流程：用一个临时声明了 seatbelt 的 opencode adapter（真实 adapter 第 4 步才声明）。"""
    setUp = p2.Phase2.setUp
    tearDown = p2.Phase2.tearDown
    script = p2.Phase2.script
    cli = p2.Phase2.cli
    meta = p2.Phase2.meta
    calls = p2.Phase2.calls

    def run_impl(self, extra_env=None):
        import dataclasses
        from agent_bridge import cli
        from agent_bridge.adapters import opencode
        spec = opencode.OpenCodeAdapter.spec
        impl = dataclasses.replace(spec.tasks["implement"], write_guard="seatbelt")
        patched = dataclasses.replace(spec, tasks=dict(spec.tasks, implement=impl))
        self.script({"lines": p2.oc_lines(p2.IMPL_REPLY)})
        out = []
        env_backup = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        os.environ.update(extra_env or {})
        try:
            with mock.patch.object(opencode.OpenCodeAdapter, "spec", patched), \
                    mock.patch("agent_bridge.core.emit", side_effect=out.append), \
                    mock.patch("agent_bridge.cli.emit", side_effect=out.append):
                try:
                    rc = cli.main(["send", "--host", "claude", "--worker", "oc", "--task", "implement",
                                   "--project", self.project, "--request-file", self.req, "--host-session", "a"])
                except SystemExit as exc:
                    rc = exc.code
        finally:
            os.environ.clear()
            os.environ.update(env_backup)
        return rc, out

    def assert_refused_before_accepted(self, rc, out, code):
        self.assertNotIn("accepted", [e.get("event") for e in out], out)
        self.assertEqual((rc, out[-1]["code"]), (2, code), out)
        self.assertEqual(self.calls(), 0)
        runs = os.listdir(os.path.join(self.data, "runs"))
        self.assertEqual(len(runs), 1)
        meta = self.meta(runs[0])
        self.assertEqual(meta["error"]["code"], "not_dispatched")   # 现有的派发前回滚
        sessions = os.path.join(self.data, "sessions.json")
        if os.path.exists(sessions):                   # 绑定从没写过（文件都没建）或已撤回
            with open(sessions, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["bindings"], {})

    def test_preflight_failure_refuses_before_accepted(self):
        # 假 sandbox-exec 退出 0 但什么都没写 → “写不了本轮临时目录”
        rc, out = self.run_impl({"FAKE_SANDBOX_MODE": "ok"})
        self.assert_refused_before_accepted(rc, out, "write_guard_unavailable")

    def test_nested_sandbox_refuses_before_accepted(self):
        rc, out = self.run_impl({"FAKE_SANDBOX_MODE": "nested_denied"})
        self.assert_refused_before_accepted(rc, out, "sandbox_unavailable")

    @unittest.skipUnless(USABLE, WHY)
    def test_real_seatbelt_dispatch_records_guard(self):
        self.env.pop("AGENT_BRIDGE_SANDBOX_EXEC")   # 用真的 /usr/bin/sandbox-exec
        self.env.pop("FAKE_SCRIPT_LOG")              # 假执行方的调用日志在写入范围外：沙箱里写不了
        rc, out = self.run_impl()
        self.assertEqual(rc, 0, out)
        accepted, final = out[0], out[-1]
        self.assertEqual(accepted["write_guard"]["kind"], "seatbelt")
        self.assertEqual(final["status"], "completed", final)
        rnd = self.meta(final["run_id"])["rounds"][0]
        self.assertEqual(rnd["write_guard"]["roots"], [rnd["write_scope"]["project"], rnd["write_scope"]["tmp"]])
