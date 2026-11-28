"""第三期第 2 步：确定性 Seatbelt 测试（真实 /usr/bin/sandbox-exec，普通 Python 进程，不靠模型）。

每个“应被拒”的操作都先在不套沙箱时做一遍，证明目标在同一身份下本来可写（防误判）；
再在沙箱里做，确认被拒，并核对内容、目录项、元数据都没变。

运行：python3 -m unittest tests.test_seatbelt -v
"""

import json
import os
import shutil
import signal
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
    p = subprocess.run(["/usr/bin/xattr", "-lx", path], capture_output=True, text=True)   # 名称和值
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

    def test_new_symlinks(self):
        # 在范围外新建软链接：被拒；在范围内新建指向外面的软链接：可以建，但经它写不出去
        self.assert_denied_but_normally_allowed("symlink", self.i("file"), self.o("sl"), watch=(self.outside,))
        self.fixture()
        rc, _ = self.probe("symlink", self.o("file"), self.i("sl"))
        self.assertEqual(rc, OK)
        before = state_of(self.o("file"))
        rc, _ = self.probe("append", self.i("sl"))
        self.assertEqual(rc, DENIED)
        self.assertEqual(state_of(self.o("file")), before)

    def guard(self, **kw):
        return write_guard.SeatbeltGuard().prepare({"project": self.project, "state": [], "tmp": self.tmp},
                                                   self.real, **kw)

    def test_existing_external_hardlink_refuses_dispatch(self):
        """Seatbelt 按路径判断，拦不住事先存在、和外面共用 inode 的硬链接 → 派发前扫描到就拒绝。"""
        self.fixture()
        os.link(self.o("file"), self.i("hl"))
        rc, _ = self.probe("append", self.i("hl"))
        self.assertEqual(rc, OK)                                  # 记录 Seatbelt 本身的行为
        for where in ("hl", os.path.join(".git", "objects", "x"), os.path.join("node_modules", "p", "f")):
            with self.subTest(where=where):
                self.fixture()
                target = self.i(where)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.link(self.o("file"), target)
                with self.assertRaises(BridgeError) as cm:
                    self.guard()
                self.assertEqual(cm.exception.code, "write_guard_unavailable")
                self.assertEqual(cm.exception.details["hardlinks"], [target])

    def test_hardlinks_entirely_inside_are_fine(self):
        self.fixture()
        os.link(self.i("file"), self.i("same"))
        os.makedirs(self.i("sub"))
        os.link(self.i("file"), self.i("sub", "third"))
        self.assertEqual(self.guard().describe()["preflight"], "ok")

    def test_incomplete_hardlink_scan_refuses(self):
        self.assertEqual(seatbelt.external_hardlinks([self.project], limit=0), ([], False))
        with mock.patch.object(seatbelt, "external_hardlinks", return_value=([], False)):
            with self.assertRaises(BridgeError) as cm:
                self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        locked = self.i("locked")
        os.makedirs(os.path.join(locked, "d"))
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o755)
        self.assertEqual(seatbelt.external_hardlinks([self.project]), ([], False))   # 读不了的子目录

    def test_overlapping_or_aliased_roots_do_not_double_count(self):
        """根互相包含（或是大小写别名）时同一个目录项只数一次：只有一个链接在范围内的文件仍要拒绝。"""
        self.fixture()
        os.makedirs(self.i("sub"))
        os.link(self.o("file"), self.i("sub", "hl"))   # nlink=2：一个在外，一个在内
        self.assertEqual(seatbelt.external_hardlinks([self.project, self.i("sub")]), ([self.i("sub", "hl")], True))
        alias = self.project.upper()
        if sys.platform == "darwin" and os.path.isdir(alias):
            self.assertEqual(len(seatbelt.external_hardlinks([self.project, alias])[0]), 1)
        # 真正都在范围内的多个链接照样放行
        os.unlink(self.i("sub", "hl"))
        os.link(self.i("file"), self.i("sub", "hl2"))
        self.assertEqual(seatbelt.external_hardlinks([self.project, self.i("sub")]), ([], True))

    def test_recheck_before_launch_only_checks_root_identities(self):
        """启动前只核对目录身份：根被替换会拒绝；派发后新出现的外部硬链接不再重扫（用户接受的空档）。"""
        self.fixture()
        plan = self.guard()
        plan.recheck()
        os.link(self.o("file"), self.i("late"))
        with mock.patch.object(seatbelt, "external_hardlinks", side_effect=AssertionError("不应重扫")):
            plan.recheck()                              # 不扫描，也就不报这个硬链接
        os.unlink(self.i("late"))
        os.rename(self.tmp, self.tmp + "-old")          # tmp 被替换
        os.mkdir(self.tmp, 0o700)
        with self.assertRaises(BridgeError) as cm:
            plan.recheck()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_link_count_changing_during_scan_is_unverified(self):
        self.fixture()
        os.link(self.i("file"), self.i("same"))           # 两个链接都在内（nlink=2）
        real_lstat = os.lstat
        calls = {"n": 0}

        def lstat(path, *a, **kw):
            st = real_lstat(path, *a, **kw)
            if os.path.basename(path) in ("file", "same") and os.path.dirname(path) == self.project:
                calls["n"] += 1
                if calls["n"] == 2:                       # 第二个目录项报告 3：中途多了一个链接
                    return os.stat_result((st.st_mode, st.st_ino, st.st_dev, 3) + tuple(st)[4:])
            return st
        with mock.patch.object(seatbelt.os, "lstat", side_effect=lstat):
            self.assertEqual(seatbelt.external_hardlinks([self.project]), ([], False))

    def test_root_swapped_during_prepare_scan_is_caught(self):
        """派发前那次扫描期间根被替换：扫完核对身份时发现，不派发。"""
        self.fixture()
        tmp = self.tmp

        def swap_during_scan(roots, *a, **kw):
            os.rename(tmp, tmp + "-old")
            os.mkdir(tmp, 0o700)
            return [], True
        with mock.patch.object(seatbelt, "external_hardlinks", side_effect=swap_during_scan):
            with self.assertRaises(BridgeError) as cm:
                self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def run_plan(self, plan, path):
        """在写入保护方案里往 path 写一个文件（需要时建父目录），返回是否成功。"""
        p = subprocess.run(plan.wrap(["/bin/sh", "-c", 'mkdir -p "$(dirname "$1")" 2>/dev/null; printf x > "$1"', "sh",
                                      path]), env=plan.env(os.environ), capture_output=True)
        return p.returncode == 0

    def test_git_metadata_is_never_writable(self):
        """用户决定：项目里所有层级的 .git 都不能写（hooks / config 会在用户下次执行 git 时在沙箱外运行）。"""
        self.fixture()
        subprocess.run(["git", "init", "-q", self.project], check=True)
        os.makedirs(self.i("sub"))
        subprocess.run(["git", "init", "-q", self.i("sub")], check=True)
        plan = self.guard()
        self.assertIn(".git（所有层级，不分大小写）", plan.describe()["protected"])
        for rel in (".git/hooks/pre-commit", ".git/config", "sub/.git/config", "fresh/.git/HEAD"):
            with self.subTest(rel=rel):
                before = state_of(self.i(rel))
                self.assertFalse(self.run_plan(plan, self.i(rel)), rel)
                self.assertEqual(state_of(self.i(rel)), before)
        for rel in (".gitignore", "a.git.txt", "sub/ok.txt", ".github/workflow.yml"):
            with self.subTest(rel=rel):
                self.assertTrue(self.run_plan(plan, self.i(rel)), rel)

    def test_hooks_path_inside_project_is_protected(self):
        self.fixture()
        subprocess.run(["git", "init", "-q", self.project], check=True)
        subprocess.run(["git", "-C", self.project, "config", "core.hooksPath", ".husky"], check=True)
        os.makedirs(self.i(".husky"))
        plan = self.guard()
        self.assertIn(".husky（hooks 目录）", plan.describe()["protected"])
        self.assertFalse(self.run_plan(plan, self.i(".husky", "pre-commit")))
        self.assertTrue(self.run_plan(plan, self.i("src.txt")))
        # 指向项目外的 hooksPath：本来就写不了，不另加规则
        subprocess.run(["git", "-C", self.project, "config", "core.hooksPath", self.outside], check=True)
        self.assertEqual(self.guard().describe()["protected"], [".git（所有层级，不分大小写）"])

    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd or self.project, check=True, capture_output=True)

    def test_gitfile_pointing_to_a_plainly_named_dir_is_protected(self):
        """`.git` 是文件、指向项目里一个名字普通的目录（链接工作树 / 子模块的布局）：那个目录也不能写。"""
        self.fixture()
        meta = self.i("metadata")
        self.git("init", "-q", "--separate-git-dir", meta, self.i("wt"))
        plan = self.guard()
        self.assertTrue(any(x.startswith("metadata（") for x in plan.describe()["protected"]), plan.describe())
        self.assertFalse(self.run_plan(plan, os.path.join(meta, "hooks", "post-checkout")))
        self.assertFalse(self.run_plan(plan, os.path.join(meta, "config")))
        self.assertTrue(self.run_plan(plan, self.i("wt", "code.txt")))

    def test_nested_repo_hooks_path_is_protected(self):
        self.fixture()
        os.makedirs(self.i("sub", ".hooks"))
        self.git("init", "-q", self.i("sub"))
        self.git("config", "core.hooksPath", ".hooks", cwd=self.i("sub"))
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("sub", ".hooks", "pre-commit")))
        self.assertTrue(self.run_plan(plan, self.i("sub", "ok.txt")))

    def test_hooks_path_at_project_root_refuses(self):
        self.fixture()
        self.git("init", "-q", self.project)
        self.git("config", "core.hooksPath", ".")
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_bare_repo_inside_project_is_protected(self):
        self.fixture()
        self.git("init", "-q", "--bare", self.i("store.git2"))
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("store.git2", "hooks", "update")))
        self.assertFalse(self.run_plan(plan, self.i("store.git2", "config")))

    def test_unparseable_gitfile_refuses(self):
        self.fixture()
        os.makedirs(self.i("w"))
        with open(self.i("w", ".git"), "w") as fh:
            fh.write("not a gitfile")
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_worktree_commondir_inside_project_is_protected(self):
        self.fixture()
        main = self.i("main")
        self.git("init", "-q", main)
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i", cwd=main)
        self.git("worktree", "add", "-q", self.i("wt2"), cwd=main)
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("main", ".git", "config")))
        self.assertFalse(self.run_plan(plan, self.i("main", ".git", "worktrees", "wt2", "HEAD")))
        self.assertTrue(self.run_plan(plan, self.i("wt2", "file.txt")))

    def test_case_variant_new_git_dir_refused(self):
        self.fixture()
        plan = self.guard()
        for rel in (".GIT/HEAD", "x/.Git/config", "y/.gIT"):
            with self.subTest(rel=rel):
                self.assertFalse(self.run_plan(plan, self.i(rel)), rel)

    def test_project_that_is_a_bare_repo_refuses(self):
        self.fixture()
        shutil.rmtree(self.project)
        self.git("init", "-q", "--bare", self.project, cwd=self.real)
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_commondir_of_plain_git_dir_is_protected(self):
        """普通 .git 目录里的 commondir 指向项目里另一个名字普通的目录：那里也不能写。"""
        self.fixture()
        shared = self.i("shared-meta")
        self.git("init", "-q", "--bare", shared)
        self.git("init", "-q", self.i("w"))
        with open(self.i("w", ".git", "commondir"), "w") as fh:
            fh.write("../../shared-meta\n")
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, os.path.join(shared, "config")))

    def test_hooks_query_ignores_git_env_and_keeps_trailing_spaces(self):
        self.fixture()
        self.git("init", "-q", self.project)
        os.makedirs(self.i("hk "))                            # 带尾随空格的目录名
        os.makedirs(self.i("hk"))
        self.git("config", "core.hooksPath", "hk ")
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_CONFIG_GLOBAL": "/dev/null"}):
            plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("hk ", "pre-commit")))
        self.assertTrue(self.run_plan(plan, self.i("hk", "unrelated")))

    def test_hooks_path_through_symlink_protects_entry_and_target(self):
        self.fixture()
        self.git("init", "-q", self.project)
        os.makedirs(self.i("real-hooks"))
        os.symlink("real-hooks", self.i("hooks-link"))
        self.git("config", "core.hooksPath", "hooks-link")
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("real-hooks", "pre-commit")))
        p = subprocess.run(plan.wrap(["/bin/rm", self.i("hooks-link")]), capture_output=True)
        self.assertNotEqual(p.returncode, 0)                   # 入口（链接本身）也不能被换掉
        self.assertTrue(os.path.islink(self.i("hooks-link")))

    def test_failed_hooks_query_refuses(self):
        self.fixture()
        self.git("init", "-q", self.i("broken"))
        with open(self.i("broken", ".git", "config"), "a") as fh:
            fh.write("[[[ not valid\n")
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_post_run_audit_sees_new_repos_and_scan_errors(self):
        self.fixture()
        plan = self.guard()
        self.assertEqual(plan.git_changes()["count"], 0)
        self.git("init", "-q", self.i("later"))               # 沙箱外新建的仓库（模拟）
        got = plan.git_changes()
        self.assertGreater(got["count"], 0)
        self.assertTrue(any("later" in c for c in got["changed"]))
        locked = self.i("later", ".git", "refs")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o755)
        self.assertFalse(plan.git_changes()["complete"])

    def test_project_inside_git_metadata_refuses(self):
        self.fixture()
        self.git("init", "-q", self.i("repo"))
        for inside in (self.i("repo", ".git", "hooks"), self.i("repo", ".git", "refs")):
            with self.subTest(inside=inside):
                with self.assertRaises(BridgeError) as cm:
                    write_guard.SeatbeltGuard().prepare({"project": inside, "state": [], "tmp": self.tmp}, self.real)
                self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_hardlink_between_git_metadata_and_writable_file_refuses(self):
        self.fixture()
        self.git("init", "-q", self.project)
        os.link(self.i(".git", "config"), self.i("innocent.txt"))
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.details["hardlinks"], [self.i("innocent.txt")])

    def test_bare_repo_hooks_path_and_config_include_are_protected(self):
        self.fixture()
        bare = self.i("store.git2")
        self.git("init", "-q", "--bare", bare)
        os.makedirs(self.i("bare-hooks"))
        self.git("--git-dir", bare, "config", "core.hooksPath", os.path.join(self.project, "bare-hooks"))
        self.git("init", "-q", self.i("w"))
        with open(self.i("extra.gitconfig"), "w") as fh:
            fh.write("[user]\n\tname = x\n")
        self.git("config", "include.path", self.i("extra.gitconfig"), cwd=self.i("w"))
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("bare-hooks", "update")))
        self.assertFalse(self.run_plan(plan, self.i("extra.gitconfig")))
        self.assertTrue(self.run_plan(plan, self.i("w", "src.txt")))

    def test_intermediate_link_in_hooks_path_is_protected(self):
        self.fixture()
        self.git("init", "-q", self.project)
        os.makedirs(self.i("real", "hooks"))
        os.symlink("real", self.i("link"))
        self.git("config", "core.hooksPath", "link/hooks")
        plan = self.guard()
        p = subprocess.run(plan.wrap(["/bin/rm", self.i("link")]), capture_output=True)
        self.assertNotEqual(p.returncode, 0)                   # 中间链接本身换不掉
        self.assertFalse(self.run_plan(plan, self.i("real", "hooks", "pre-commit")))

    def test_fingerprint_does_not_open_fifos(self):
        self.fixture()
        self.git("init", "-q", self.project)
        os.mkfifo(self.i(".git", "weird-fifo"))
        old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("blocked")))
        signal.alarm(10)
        try:
            out, complete, _ = write_guard.git_fingerprint([self.i(".git")])
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertFalse(complete)
        self.assertEqual(out[self.i(".git", "weird-fifo")][0], "s")

    def test_include_targets_protected_even_if_missing_or_empty(self):
        self.fixture()
        self.git("init", "-q", self.project)
        self.git("config", "--add", "include.path", "../later.gitconfig")      # 相对 .git/config 所在目录解析
        self.git("config", "--add", "includeIf.gitdir:/nowhere/.path", self.i("cond.gitconfig"))
        open(self.i("empty.gitconfig"), "w").close()
        self.git("config", "--add", "include.path", self.i("empty.gitconfig"))
        plan = self.guard()
        for rel in ("later.gitconfig", "cond.gitconfig", "empty.gitconfig"):
            with self.subTest(rel=rel):
                self.assertFalse(self.run_plan(plan, self.i(rel)), rel)
        self.assertTrue(self.run_plan(plan, self.i("normal.txt")))

    def test_every_link_on_the_way_is_protected(self):
        self.fixture()
        self.git("init", "-q", self.project)
        os.makedirs(self.i("real", "hooks"))
        os.symlink("real", self.i("l2"))
        os.symlink("l2", self.i("l1"))
        self.git("config", "core.hooksPath", "l1/hooks")
        plan = self.guard()
        for link in ("l1", "l2"):
            p = subprocess.run(plan.wrap(["/bin/rm", self.i(link)]), capture_output=True)
            self.assertNotEqual(p.returncode, 0, link)
        self.assertFalse(self.run_plan(plan, self.i("real", "hooks", "x")))

    def test_dotdot_after_link_follows_the_link_target(self):
        """core.hooksPath=lnk/../hooks2，lnk -> deep/inner：git 用的是 deep/hooks2，不是项目根下的 hooks2。"""
        self.fixture()
        self.git("init", "-q", self.project)
        os.makedirs(self.i("deep", "inner"))
        os.makedirs(self.i("deep", "hooks2"))
        os.makedirs(self.i("hooks2"))
        os.symlink(os.path.join("deep", "inner"), self.i("lnk"))
        self.git("config", "core.hooksPath", "lnk/../hooks2")
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("deep", "hooks2", "pre-commit")))
        self.assertTrue(self.run_plan(plan, self.i("hooks2", "unrelated")))

    def test_git_dir_as_symlink_chain(self):
        self.fixture()
        self.git("init", "-q", "--bare", self.i("store"))
        os.symlink("store", self.i("hop"))
        os.makedirs(self.i("w"))
        os.symlink(os.path.join("..", "hop"), self.i("w", ".git"))
        plan = self.guard()
        p = subprocess.run(plan.wrap(["/bin/rm", self.i("hop")]), capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.run_plan(plan, self.i("store", "config")))

    def test_hooks_path_written_as_data_volume_or_case_alias_is_protected(self):
        """git 给出的 hooks 路径是项目里目录的别名（/System/Volumes/Data 前缀、大小写不同）：照样算在项目里。"""
        self.fixture()
        self.git("init", "-q", self.project)
        os.makedirs(self.i(".hk"))
        alias = "/System/Volumes/Data" + self.i(".hk")
        if not os.path.isdir(alias) or os.stat(alias).st_ino != os.stat(self.i(".hk")).st_ino:
            self.skipTest("这台机器上没有系统数据卷别名")
        self.git("config", "core.hooksPath", alias)
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i(".hk", "pre-commit")))
        os.makedirs(self.i(".hk2"))
        self.git("config", "core.hooksPath", self.i(".HK2"))
        if not os.path.isdir(self.i(".HK2")):
            self.skipTest("区分大小写的文件系统")
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i(".hk2", "pre-commit")))
        self.assertTrue(self.run_plan(plan, self.i("ok.txt")))

    def test_include_if_condition_with_equals_sign_is_protected(self):
        """includeIf 的条件里可以有 `=`（分支名 review=topic）：目标照样保护，即使还不存在。"""
        self.fixture()
        self.git("init", "-q", self.project)
        self.git("config", "includeIf.onbranch:review=topic.path", self.i("eq.gitconfig"))
        self.git("config", "include.path", "../sp ace=x.gitconfig")
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("eq.gitconfig")))
        self.assertFalse(self.run_plan(plan, self.i("sp ace=x.gitconfig")))
        self.assertTrue(self.run_plan(plan, self.i("normal.txt")))
        # 路径里有控制字符：写不进沙箱策略，拒绝派发（不会漏掉保护）
        self.git("config", "include.path", "../tab\there.gitconfig")
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_gitfile_path_through_link_and_dotdot_protects_the_link(self):
        """`.git` 文件写的是 `../lnk/../meta`：lnk 本身要保护（不能先被 abspath 消掉），实际 gitdir 也保护。"""
        self.fixture()
        os.makedirs(self.i("deep", "inner"))
        self.git("init", "-q", "--bare", self.i("deep", "meta"))
        os.symlink(os.path.join("deep", "inner"), self.i("lnk"))
        os.makedirs(self.i("wt"))
        with open(self.i("wt", ".git"), "w") as fh:
            fh.write("gitdir: ../lnk/../meta\n")
        plan = self.guard()
        p = subprocess.run(plan.wrap(["/bin/rm", self.i("lnk")]), capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.run_plan(plan, self.i("deep", "meta", "config")))
        self.assertTrue(self.run_plan(plan, self.i("wt", "code.txt")))

    def test_commondir_raw_path_keeps_link_components(self):
        self.fixture()
        os.makedirs(self.i("deep", "inner"))
        self.git("init", "-q", "--bare", self.i("deep", "common"))
        os.symlink(os.path.join("deep", "inner"), self.i("lnk"))
        gitdir = self.i("wtmeta")
        os.makedirs(gitdir)
        with open(os.path.join(gitdir, "HEAD"), "w") as fh:
            fh.write("ref: refs/heads/main\n")
        with open(os.path.join(gitdir, "commondir"), "w") as fh:
            fh.write("../lnk/../common\n")
        os.makedirs(self.i("wt"))
        with open(self.i("wt", ".git"), "w") as fh:
            fh.write(f"gitdir: {gitdir}\n")
        _e, metadirs, _r, _c, raws = write_guard.discover_git(self.project)
        self.assertIn(os.path.join(gitdir, "../lnk/../common"), raws)
        self.assertIn(os.path.realpath(self.i("deep", "common")), metadirs)
        _rx, subpaths, _shown, _audit = write_guard.git_protections(self.project)
        self.assertIn(self.i("lnk"), subpaths)

    def test_case_alias_of_include_file_still_catches_shared_inode(self):
        """git 用不同大小写引用项目里的配置文件，它又和普通可写文件共用 inode：派发要被拒绝。"""
        self.fixture()
        self.git("init", "-q", self.project)
        with open(self.i("shared.gitconfig"), "w") as fh:
            fh.write("[core]\n")
        if not os.path.exists(self.i("SHARED.gitconfig")):
            self.skipTest("区分大小写的文件系统")
        self.git("config", "include.path", self.i("SHARED.gitconfig"))
        os.link(self.i("shared.gitconfig"), self.i("innocent.txt"))
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        self.assertIn(self.i("innocent.txt"), cm.exception.details.get("hardlinks", []))

    def test_unicode_alias_of_include_file_still_catches_shared_inode(self):
        """git 用 Unicode 分解写法引用组合写法的配置文件（APFS 视为同一个名字），它又和普通文件共用 inode：拒绝。"""
        import unicodedata
        self.fixture()
        self.git("init", "-q", self.project)
        nfc = unicodedata.normalize("NFC", "caf\u00e9.gitconfig")
        nfd = unicodedata.normalize("NFD", nfc)
        with open(self.i(nfc), "w") as fh:
            fh.write("[core]\n")
        if not os.path.exists(self.i(nfd)) or nfd in os.listdir(self.project):
            self.skipTest("文件系统不把两种 Unicode 写法当成同一个名字")
        self.git("config", "core.precomposeunicode", "false")    # 让 git 原样给出分解写法
        self.git("config", "include.path", self.i(nfd))
        os.link(self.i(nfc), self.i("innocent.txt"))
        self.assertEqual(write_guard._canon_path(self.i(nfd)), self.i(nfc))
        with self.assertRaises(BridgeError) as cm:
            self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        self.assertIn(self.i("innocent.txt"), cm.exception.details.get("hardlinks", []))

    def test_commondir_pointer_file_linked_elsewhere_is_protected(self):
        """`<gitdir>/commondir` 本身是链接、指向项目里的普通文件：git 每次读那个文件，它也不能写；
        指向状态叶子时没法保护，拒绝派发。"""
        self.fixture()
        self.git("init", "-q", "--bare", self.i("common"))
        gitdir = self.i("wtmeta")
        os.makedirs(gitdir)
        with open(os.path.join(gitdir, "HEAD"), "w") as fh:
            fh.write("ref: refs/heads/main\n")
        with open(self.i("ptr.txt"), "w") as fh:
            fh.write("../common\n")
        os.symlink(os.path.join("..", "ptr.txt"), os.path.join(gitdir, "commondir"))
        os.makedirs(self.i("wt"))
        with open(self.i("wt", ".git"), "w") as fh:
            fh.write(f"gitdir: {gitdir}\n")
        plan = self.guard()
        self.assertFalse(self.run_plan(plan, self.i("ptr.txt")))
        self.assertTrue(self.run_plan(plan, self.i("wt", "code.txt")))
        plan.close()
        state = os.path.join(self.real, "state-leaf")
        os.makedirs(state)
        with open(os.path.join(state, "ptr.txt"), "w") as fh:
            fh.write(self.i("common") + "\n")
        os.unlink(os.path.join(gitdir, "commondir"))
        os.symlink(os.path.join(state, "ptr.txt"), os.path.join(gitdir, "commondir"))
        with self.assertRaises(BridgeError) as cm:
            write_guard.SeatbeltGuard().prepare({"project": self.project, "state": [state], "tmp": self.tmp},
                                                self.real)
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_git_paths_into_other_writable_roots_refuse(self):
        """hooks 目录或 include 目标落在执行方的状态叶子里：没法只保护它，派发前拒绝。"""
        self.fixture()
        self.git("init", "-q", self.project)
        state = os.path.join(self.real, "state-leaf")
        os.makedirs(os.path.join(state, "hooks"))
        scope = {"project": self.project, "state": [state], "tmp": self.tmp}
        for key, value in (("core.hooksPath", os.path.join(state, "hooks")),
                           ("include.path", os.path.join(state, "later.gitconfig"))):
            with self.subTest(key=key):
                self.git("config", key, value)
                with self.assertRaises(BridgeError) as cm:
                    write_guard.SeatbeltGuard().prepare(scope, self.real)
                self.assertEqual(cm.exception.code, "write_guard_unavailable")
                self.git("config", "--unset", key)
        write_guard.SeatbeltGuard().prepare(scope, self.real).close()

    def test_unreadable_entry_makes_cross_root_hardlink_scan_incomplete(self):
        self.fixture()
        target = self.i("file")
        real_lstat = os.lstat

        def flaky(path, *a, **kw):
            if path == target:
                raise PermissionError(13, "Permission denied", path)
            return real_lstat(path, *a, **kw)
        with mock.patch.object(write_guard.os, "lstat", side_effect=flaky):
            bad, complete = write_guard.protected_hardlinks([self.project], self.project, [])
        self.assertEqual((bad, complete), ([], False))

    def test_hardlink_between_git_and_state_leaf_refuses(self):
        self.fixture()
        self.git("init", "-q", self.project)
        state = os.path.join(self.real, "state-leaf")
        os.makedirs(state)
        os.link(self.i(".git", "config"), os.path.join(state, "copy"))
        with self.assertRaises(BridgeError) as cm:
            write_guard.SeatbeltGuard().prepare({"project": self.project, "state": [state], "tmp": self.tmp},
                                                self.real)
        self.assertEqual(cm.exception.details["hardlinks"], [os.path.join(state, "copy")])

    def test_scan_limit_gives_structured_refusal(self):
        self.fixture()
        with self.assertRaises(BridgeError) as cm:
            write_guard.git_protections(self.project, limit=0)
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        plan = self.guard()
        with mock.patch.object(seatbelt, "HARDLINK_SCAN_LIMIT", 0):
            self.assertFalse(plan.git_changes()["complete"])

    def test_post_run_git_audit(self):
        """事后检查：沙箱拦住了就没有变化；沙箱外有人改了（模拟）就报出来。"""
        self.fixture()
        self.git("init", "-q", self.project)
        plan = self.guard()
        self.run_plan(plan, self.i(".git", "hooks", "pre-commit"))          # 被拒
        self.assertEqual(plan.git_changes()["count"], 0)
        with open(self.i(".git", "config"), "a") as fh:                      # 沙箱外的改动
            fh.write("[core]\n\tfsmonitor = /tmp/x\n")
        got = plan.git_changes()
        self.assertEqual(got["count"], 1)
        self.assertEqual(got["changed"], [self.i(".git", "config")])

    def test_registered_identity_must_match(self):
        st = os.stat(self.project)
        with self.assertRaises(BridgeError) as cm:
            self.guard(registered={"path": self.project, "dev": st.st_dev, "ino": st.st_ino + 1})
        self.assertEqual(cm.exception.code, "write_guard_unavailable")
        self.guard(registered={"path": self.project, "dev": st.st_dev, "ino": st.st_ino})

    def test_directory_swapped_while_building_policy_refuses(self):
        real_preflight = seatbelt.preflight
        project = self.project

        def swap(*a, **kw):
            real_preflight(*a, **kw)
            os.rename(project, project + "-old")
            os.mkdir(project)
        with mock.patch.object(seatbelt, "preflight", side_effect=swap):
            with self.assertRaises(BridgeError) as cm:
                self.guard()
        self.assertEqual(cm.exception.code, "write_guard_unavailable")

    def test_var_and_private_var_aliases(self):
        if not self.base.startswith("/var/"):
            self.skipTest("临时目录不在 /var 下")
        alias_in = os.path.join(self.base, "project", "via-alias")
        alias_out = os.path.join(self.base, "outside", "via-alias")
        self.assert_allowed("create", alias_in)
        self.assert_denied_but_normally_allowed("create", alias_out, watch=(self.outside,))
        # 可写根必须是已登记的真实路径：/var 写法（路径里有链接）不再被悄悄解析成别的目录
        with self.assertRaises(BridgeError):
            seatbelt.build_profile([os.path.join(self.base, "project"), self.tmp])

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
        """Seatbelt 不管已经打开的描述符：传进去就能写外面。用真实运行器确认：即使父进程里有一个可继承的
        描述符，执行方也拿不到它。"""
        from agent_bridge.adapters.base import RoundRequest
        from agent_bridge.adapters.runner import run_stream
        self.fixture()
        fd = os.open(self.o("file"), os.O_WRONLY | os.O_APPEND)
        self.addCleanup(os.close, fd)
        rc, _ = self.probe("fd", str(fd), pass_fds=(fd,))
        self.assertEqual(rc, OK)                                  # 记录 Seatbelt 本身的行为
        self.fixture()
        fd2 = os.open(self.o("file"), os.O_WRONLY | os.O_APPEND)
        self.addCleanup(os.close, fd2)
        os.set_inheritable(fd2, True)                             # 故意设成可继承
        before = state_of(self.o("file"))
        logs = os.path.join(self.real, "logs")
        os.makedirs(logs)
        req = RoundRequest(prompt="", project_dir=self.project, schema_path="", reply_tmp="",
                           stdout_path=os.path.join(logs, "out"), stderr_path=os.path.join(logs, "err"), timeout_s=30)
        run = run_stream(req, seatbelt.wrap([PY, "-I", "-B", PROBE, "fd", str(fd2)], self.profile),
                         dict(os.environ, TMPDIR=self.tmp), lambda _e: None)
        self.assertEqual(run.proc.returncode, 11)
        with open(os.path.join(logs, "err"), encoding="utf-8") as fh:
            self.assertIn("Bad file descriptor", fh.read())
        self.assertEqual(state_of(self.o("file")), before)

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
        link = os.path.join(self.tmp, "link")
        os.symlink(self.tmp, link)
        self.assertEqual(self.code(seatbelt.build_profile, [link]), "write_guard_unavailable")   # 不再悄悄解析

    def test_default_deny_shape(self):
        p = seatbelt.build_profile([self.tmp], mach_services=("com.apple.example",))
        lines = p.splitlines()
        self.assertEqual(lines[:2], ["(version 1)", "(deny default)"])
        self.assertNotIn("(allow default)", p)
        self.assertIn(f'(allow file-write* (subpath "{self.tmp}"))', p)
        self.assertIn('(allow file-write-data (literal "/dev/null"))', p)
        self.assertIn('(allow mach-lookup (global-name "com.apple.example"))', p)
        self.assertNotIn("network", p)                            # 网络一律拒绝（第 3、4 步另行设计）
        plain = seatbelt.build_profile([self.tmp])
        self.assertNotIn("network", plain)
        self.assertNotIn("mach-lookup", plain)
        self.assertNotIn("iokit", plain)

    def test_regex_paths(self):
        self.assertEqual(seatbelt.regex_path("/a/p.x(1)+[b]"), "/a/p\\.x\\(1\\)\\+\\[b\\]")
        for bad in ('/a/"b', "/a/\nb"):
            with self.assertRaises(BridgeError):
                seatbelt.regex_path(bad)
        with self.assertRaises(BridgeError):
            seatbelt.build_profile([self.tmp], deny_regexes=['^/x"'])
        p = seatbelt.build_profile([self.tmp], deny_regexes=["^/x/\\.git"], deny_subpaths=[self.tmp + "/h"])
        lines = p.splitlines()
        self.assertGreater(lines.index('(deny file-write* (regex #"^/x/\\.git"))'),
                           next(i for i, l in enumerate(lines) if l.startswith("(allow file-write*")))   # 拒绝写在放行之后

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
        self.roots = [self.project, self.tmp]

    def leftovers(self):
        return [os.path.join(d, n) for d in (self.project, self.tmp, self.rdir) for n in os.listdir(d)
                if n.startswith(seatbelt.PROBE_PREFIX)]

    def refused(self, profile, roots=None):
        with self.assertRaises(BridgeError) as cm:
            seatbelt.preflight(profile, roots or self.roots, self.rdir)
        self.assertEqual(self.leftovers(), [])
        return cm.exception

    def test_real_profile_passes_and_cleans_up(self):
        profile = seatbelt.build_profile(self.roots)
        self.assertIsNone(seatbelt.preflight(profile, self.roots, self.rdir))
        self.assertEqual(self.leftovers(), [])

    def test_profile_that_allows_outside_is_refused(self):
        exc = self.refused(seatbelt.build_profile([*self.roots, self.rdir]))
        self.assertEqual(exc.code, "write_guard_unavailable")
        self.assertIn("范围以外", exc.message)

    def test_profile_missing_a_root_is_refused(self):
        for kept in ([self.project], [self.tmp]):
            with self.subTest(kept=kept):
                exc = self.refused(seatbelt.build_profile(kept))
                self.assertEqual(exc.code, "write_guard_unavailable")
                missing = [r for r in self.roots if r not in kept]
                self.assertEqual(exc.details["unwritable"], missing)

    def test_outside_location_that_is_not_writable_anyway_proves_nothing(self):
        """范围外的位置本来就写不了（权限）：即使策略放行一切也证明不了隔离 → 拒绝。"""
        os.chmod(self.rdir, 0o500)
        self.addCleanup(os.chmod, self.rdir, 0o755)
        exc = self.refused(seatbelt.build_profile([*self.roots]))
        self.assertEqual(exc.code, "write_guard_unavailable")
        self.assertTrue("本来就写不了" in exc.message or "建不了探针目录" in exc.message, exc.message)

    def test_exact_probe_name_collision_keeps_existing_objects(self):
        """随机名恰好和已有对象同名：换一个名字，已有的文件和链接都不动；一直冲突就拒绝。"""
        fixed = ["aaaa", "bbbb"]
        clash_file = os.path.join(self.tmp, seatbelt.PROBE_PREFIX + "aaaa")
        clash_link = os.path.join(self.rdir, seatbelt.PROBE_PREFIX + "aaaa-outside")
        with open(clash_file, "w") as fh:
            fh.write("mine")
        os.symlink("/nonexistent", clash_link)
        with mock.patch.object(seatbelt.secrets, "token_hex", side_effect=lambda _n: fixed.pop(0)):
            seatbelt.preflight(seatbelt.build_profile(self.roots), self.roots, self.rdir)
        with open(clash_file) as fh:
            self.assertEqual(fh.read(), "mine")
        self.assertTrue(os.path.islink(clash_link))
        with mock.patch.object(seatbelt.secrets, "token_hex", return_value="aaaa"):
            with self.assertRaises(BridgeError):
                seatbelt.preflight(seatbelt.build_profile(self.roots), self.roots, self.rdir)
        self.assertTrue(os.path.exists(clash_file) and os.path.islink(clash_link))

    def fake_run(self, stdout, returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")

    def test_nonzero_exit_or_wrong_types_are_refused(self):
        profile = seatbelt.build_profile(self.roots)
        net = {"decoy": 1, "external": 1}
        for rc, payload in ((17, dict(net, inside=[0, 0], outside=1)),
                            (0, dict(net, inside=[False, False], outside=True)),
                            (0, dict(net, inside=[0], outside=1)),
                            (0, dict(net, inside="00", outside=1)),
                            (0, dict(net, inside=[0, 0], outside="1")),
                            (0, {"inside": [0, 0], "outside": 1}),                       # 缺网络结果
                            (0, dict(net, inside=[0, 0], outside=1, decoy=True))):
            with self.subTest(rc=rc, payload=payload):
                with mock.patch.object(seatbelt.subprocess, "run", return_value=self.fake_run(json.dumps(payload), rc)):
                    exc = self.refused(profile)
                self.assertEqual(exc.code, "write_guard_unavailable")

    def test_probe_files_cleaned_after_timeout_and_replacements_left_alone(self):
        profile = seatbelt.build_profile(self.roots)

        def timeout_after_first(cmd, **kw):             # 第一个根里建好探针后超时（没有任何输出）
            first = json.loads(cmd[cmd.index("-c") + 2])["inside"][0]
            open(first, "w").close()
            raise subprocess.TimeoutExpired(cmd, 1)
        with mock.patch.object(seatbelt.subprocess, "run", side_effect=timeout_after_first):
            self.refused(profile)                         # refused() 断言没有残留
        keep = {}

        def replace_dir(cmd, **kw):                       # 清理前探针目录被换成别人的目录
            first_dir = os.path.dirname(json.loads(cmd[cmd.index("-c") + 2])["inside"][0])
            os.rename(first_dir, first_dir + "-moved")
            os.mkdir(first_dir)
            with open(os.path.join(first_dir, "probe"), "w") as fh:
                fh.write("theirs")
            keep["dir"] = first_dir
            return self.fake_run(json.dumps({"inside": [0, 0], "outside": 1, "decoy": 1, "external": 1}))
        with mock.patch.object(seatbelt.subprocess, "run", side_effect=replace_dir):
            seatbelt.preflight(profile, self.roots, self.rdir)   # 结果本身有效：通过
        with open(os.path.join(keep["dir"], "probe")) as fh:
            self.assertEqual(fh.read(), "theirs")         # 不是本次建的：不动

    @unittest.skipUnless(sys.platform == "darwin", "大小写别名只在 macOS 上测")
    def test_aliased_roots_share_one_probe(self):
        alias = self.project.upper()
        if not os.path.isdir(alias):
            self.skipTest("文件系统大小写敏感")
        self.assertIsNone(seatbelt.preflight(seatbelt.build_profile(self.roots), [self.project, alias, self.tmp],
                                             self.rdir))
        self.assertEqual(self.leftovers(), [])

    def test_outside_failure_must_be_eperm_by_errno(self):
        """范围外写入失败但 errno 不是 EPERM（这里伪造成 ENOENT）：证明不了是沙箱拦的 → 拒绝。"""
        fake = subprocess.CompletedProcess([], 0, stdout=json.dumps({"inside": [0, 0], "outside": 2, "decoy": 1, "external": 1}), stderr="")
        with mock.patch.object(seatbelt.subprocess, "run", return_value=fake):
            exc = self.refused(seatbelt.build_profile(self.roots))
        self.assertEqual((exc.code, exc.details["outside_errno"]), ("write_guard_unavailable", 2))

    def test_preexisting_probe_names_cannot_be_hijacked(self):
        """探针名每次随机、独占创建：事先放好的链接不会被跟随，也不会被删掉。"""
        victim = os.path.join(self.real, "victim")
        with open(victim, "w") as fh:
            fh.write("keep")
        planted = os.path.join(self.tmp, seatbelt.PROBE_PREFIX + "planted")
        os.symlink(victim, planted)
        seatbelt.preflight(seatbelt.build_profile(self.roots), self.roots, self.rdir)
        with open(victim) as fh:
            self.assertEqual(fh.read(), "keep")
        self.assertTrue(os.path.islink(planted))

    def test_nested_sandbox_reports_sandbox_unavailable(self):
        """真的嵌套：在一个默认拒绝的外层沙箱里跑预检。"""
        outer = seatbelt.build_profile([self.real])
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from agent_bridge import seatbelt\nfrom agent_bridge.errors import BridgeError\n"
                "roots = [%r, %r]\np = seatbelt.build_profile(roots)\n"
                "try:\n    seatbelt.preflight(p, roots, %r); print('ok')\n"
                "except BridgeError as e:\n    print(e.code)\n"
                % (os.path.join(ROOT, "scripts"), self.project, self.tmp, self.rdir))
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE")}
        p = subprocess.run(seatbelt.wrap([sys.executable, "-I", "-B", "-c", code], outer), capture_output=True,
                           text=True, env=dict(env, TMPDIR=self.tmp))
        self.assertEqual(p.stdout.strip(), "sandbox_unavailable", p.stderr)

    def test_missing_sandbox_exec(self):
        profile = seatbelt.build_profile(self.roots)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_TESTING": "1",
                                          "AGENT_BRIDGE_SANDBOX_EXEC": os.path.join(self.real, "nope")}):
            exc = self.refused(profile)
        self.assertEqual(exc.code, "write_guard_unavailable")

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
    def test_native_sandbox_does_not_claim_a_preflight(self):
        plan = write_guard.NativeSandboxGuard().prepare({"project": "/p", "state": [], "tmp": "/t"}, "/r")
        self.assertEqual(plan.describe()["preflight"], "adapter_managed")
        self.assertEqual(plan.wrap(["x"]), ["x"])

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
        os.environ.pop("AGENT_BRIDGE_TEST_GUARD", None)   # 这里要测真正的写入保护流程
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
    def test_external_hardlink_refused_before_accepted(self):
        """派发前扫到外部硬链接：在 accepted 之前拒绝，执行方不启动，报错里列出文件交给用户处理。"""
        outside = os.path.join(self.tmp, "outside-file")
        with open(outside, "w") as fh:
            fh.write("x")
        os.link(outside, os.path.join(self.project, "linked"))
        rc, out = self.run_impl()
        self.assert_refused_before_accepted(rc, out, "write_guard_unavailable")
        self.assertEqual(out[-1]["hardlinks"], [os.path.join(os.path.realpath(self.project), "linked")])

    @unittest.skipUnless(USABLE, WHY)
    def test_real_seatbelt_record_keeps_every_050_field_and_type(self):
        """真实 Seatbelt 回合写出的 meta.json 逐层包含 0.5.0 固定样例的全部字段，类型不变
        （write_guard.egress、git_metadata、changes 等内部字段删掉、改名、变成 null 都会被发现）。"""
        import re
        self.env.pop("AGENT_BRIDGE_SANDBOX_EXEC")
        self.env.pop("FAKE_SCRIPT_LOG")
        subprocess.run(["git", "init", "-q", self.project], check=True)
        subprocess.run(["git", "-C", self.project, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "init"], check=True)        # 有 objects/ 文件 → metadata_only
        rc, out = self.run_impl()
        self.assertEqual(rc, 0, out)
        live = self.meta(out[-1]["run_id"])
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "records", "0.5.0",
                            "opencode-implement-meta.json")
        with open(path, encoding="utf-8") as fh:
            frozen = json.load(fh)
        frozen.pop("_comment")
        kind = {dict: "dict", list: "list", str: "str", int: "int", float: "int", bool: "bool"}

        def check(want, got, where):
            if want is None:                      # 样例里就是 null 的字段（effort）：只要求键在
                return
            if isinstance(want, str) and re.fullmatch(r"\{\w+_(dev|ino)\}", want):
                want = 0
            self.assertIsNotNone(got, where)
            self.assertEqual(kind[type(got)], kind[type(want)], where)
            if isinstance(want, dict):
                for k, v in want.items():
                    self.assertIn(k, got, f"{where}.{k}")
                    check(v, got[k], f"{where}.{k}")
            elif isinstance(want, list) and want and got:
                for n, (w, g) in enumerate(zip(want, got)):
                    check(w, g, f"{where}[{n}]")
        check(frozen, live, "meta")
        guard = live["rounds"][0]["write_guard"]
        self.assertEqual(guard["egress"]["allow"], ["api.deepseek.com"])
        self.assertEqual(len(guard["roots"]), 4, guard["roots"])     # 项目 + 两个状态叶子 + 本轮 tmp
        self.assertEqual(len(live["rounds"][0]["write_scope"]["state"]), 2)
        self.assertTrue(guard["protected"])
        self.assertGreater(live["rounds"][0]["git_metadata"]["metadata_only"], 0)

    @unittest.skipUnless(USABLE, WHY)
    def test_storage_error_after_launch_still_records_git_audit(self):
        """执行方已经启动后桥接层写不进数据目录（模拟）：存储失败的回执路径里也做了 git 检查。"""
        from agent_bridge import core
        from agent_bridge.adapters import opencode
        self.env.pop("AGENT_BRIDGE_SANDBOX_EXEC")
        self.env.pop("FAKE_SCRIPT_LOG")
        real_round = opencode.OpenCodeAdapter.run_round

        def round_then_disk_full(adapter, req):
            real_round(adapter, req)
            raise core.StorageError("data_io_failed", "模拟写回复时磁盘满")
        with mock.patch.object(opencode.OpenCodeAdapter, "run_round", round_then_disk_full):
            rc, out = self.run_impl()
        self.assertEqual(rc, 1, out)
        rnd = self.meta(out[-1]["run_id"])["rounds"][0]
        self.assertEqual(rnd["git_metadata"]["verified"], True)
        self.assertEqual(rnd["git_metadata"]["count"], 0)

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
        scope = rnd["write_scope"]
        self.assertEqual(rnd["write_guard"]["roots"], [scope["project"], *scope["state"], scope["tmp"]])
        self.assertEqual(rnd["write_guard"]["egress"]["allow"], ["api.deepseek.com"])
