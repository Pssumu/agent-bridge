"""0.6.1 移除了写入任务和 opencode：历史记录、旧绑定和旧配置的兼容（Codex 讨论定稿的第 8 条）。

记录直接按固定样例种进数据目录（不再经写入入口创建），配置里也没有原来的 opencode 执行方——就是用户升级后的环境。
全部用假 CLI。
"""

import json
import os
import shutil
import sys
import unittest

import test_bridge as tb

sys.path.insert(0, os.path.join(tb.ROOT, "scripts"))
from agent_bridge import paths  # noqa: E402
from agent_bridge.errors import BridgeError  # noqa: E402

SAMPLE = os.path.join(tb.ROOT, "tests", "fixtures", "records", "0.5.0", "opencode-implement-meta.json")
REPLY_MD = "# 写入边界验收 · 第 1 轮结果\n\n- 结果：**已完成**\n"


class History(unittest.TestCase):
    setUp, tearDown, write = tb.Bridge.setUp, tb.Bridge.tearDown, tb.Bridge.write
    run_cli, send, calls = tb.Bridge.run_cli, tb.Bridge.send, tb.Bridge.calls

    # ------------------------------------------------------------------ 夹具

    def meta(self, run_id):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def save_meta(self, run_id, meta):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)

    def bind(self, run_id, worker, task, session="a"):
        path = os.path.join(self.data, "sessions.json")
        data = {"version": 1, "bindings": {}}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        data["bindings"][f"claude:{session}#{worker}#{task}"] = {
            "run_id": run_id, "worker": worker, "task": task, "host": "claude", "session": session}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

    def seed(self, run_id, meta, reply_md=REPLY_MD):
        """把一条历史 run 种进数据目录：meta.json + 第 1 轮已保存的回复。"""
        rdir = os.path.join(self.data, "runs", run_id, "rounds", "01")
        os.makedirs(rdir)
        with open(os.path.join(rdir, "reply.md"), "w", encoding="utf-8") as fh:
            fh.write(reply_md)
        with open(os.path.join(rdir, "reply.json"), "w", encoding="utf-8") as fh:
            json.dump({"status": "done", "summary": "写好了", "files_changed": [], "notes": [], "questions": []}, fh)
        self.save_meta(run_id, meta)

    def seed_050_write_run(self, run_id="20261128-084422-写入边界验收-a1b2c3", worker="deepseek-oc"):
        with open(SAMPLE, encoding="utf-8") as fh:
            text = fh.read()
        data, project = os.path.realpath(self.data), os.path.realpath(self.project)
        for k, v in {"{project}": project, "{data}": data, "{run_dir}": os.path.join(data, "runs", run_id),
                     "{run_id}": run_id, "{worker}": worker, "{session}": "a", "{native_session}": "ses_old"}.items():
            text = text.replace(k, v)
        meta = json.loads(text)
        meta.pop("_comment")
        for key in ("project", "state_root"):
            meta["write_scope"][key].update(dev=1, ino=2)
        self.seed(run_id, meta)
        self.bind(run_id, worker, "implement")
        return run_id, meta

    def seed_opencode_review_run(self, worker="deepseek", run_id="20261128-090000-旧审核-d4e5f6"):
        meta = {"run_id": run_id, "title": "旧审核", "task": "review", "host": "claude", "host_session": "claude:a",
                "worker": worker, "adapter": "opencode", "agent": "opencode", "project_dir": os.path.realpath(self.project),
                "native_session_id": "ses_oc", "status": "completed", "attachments": [],
                "created": "2026-11-28T09:00:00-05:00", "updated": "2026-11-28T09:01:00-05:00",
                "rounds": [{"n": 1, "status": "completed", "started": "2026-11-28T09:00:00-05:00",
                            "ended": "2026-11-28T09:01:00-05:00", "attachments": []}]}
        self.seed(run_id, meta, reply_md="# 旧审核 · 第 1 轮回复\n")
        self.bind(run_id, worker, "review")
        return run_id, meta

    def resume(self, run_id, session="a"):
        return self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", session)

    # ------------------------------------------------------------------ 历史写入 run

    def test_050_write_run_can_be_viewed_but_not_resumed(self):
        run_id, frozen = self.seed_050_write_run()
        rc, ev = self.run_cli("list")
        self.assertEqual(rc, 0, ev)
        self.assertIn(run_id, [r["run_id"] for r in ev[-1]["runs"]])
        rc, ev = self.run_cli("show", "--run", run_id, "--json")
        self.assertEqual(rc, 0, ev)
        self.assertEqual(ev[-1]["meta"]["write_scope"], frozen["write_scope"])
        self.assertEqual(ev[-1]["reply"]["summary"], "写好了")
        rc, out = self.run_cli("show", "--run", run_id)      # Markdown：直接给已保存的 reply.md
        self.assertEqual((rc, out), (0, REPLY_MD))
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "a")
        self.assertEqual(rc, 0, ev)
        item = next(r for r in ev[-1]["runs"] if r["run_id"] == run_id)
        self.assertEqual((item["task"], item["resumable"], item["not_resumable"]["reason"]),
                         ("implement", False, "task_removed"))
        self.assertIsNone(ev[-1]["run_id"])                 # 不会被当成可续接的唯一话题
        before = self.meta(run_id)
        rc, ev = self.resume(run_id)                        # 配置里早就没有 deepseek-oc：也先报“任务已移除”
        self.assertEqual((rc, ev[-1]["code"], ev[-1]["reason"]), (2, "unsupported_task", "task_removed"), ev)
        self.assertIn("show", ev[-1]["message"])
        self.assertEqual(self.meta(run_id), before)
        self.assertFalse(os.path.exists(self.log))          # 执行方一次都没启动

    def test_old_write_binding_does_not_block_a_new_review(self):
        self.seed_050_write_run(worker="codex")             # 同一个执行方名、同一个对话：旧写入绑定
        rc, ev = self.send(session="a")
        self.assertEqual((rc, ev[0]["event"]), (0, "accepted"), ev)

    def test_pending_marker_on_old_write_run_is_released_by_hand_only(self):
        run_id, meta = self.seed_050_write_run()
        meta["rounds"][0]["cleanup_pending"] = {"id": "m1", "round": 1, "pgid": 999999, "since": meta["created"]}
        self.save_meta(run_id, meta)
        rc, ev = self.run_cli("list")
        self.assertEqual(rc, 0, ev)
        rc, ev = self.run_cli("release", "--run", run_id, "--marker", "m1")
        self.assertEqual((rc, ev[-1]["event"]), (0, "released"), ev)
        self.assertNotIn("cleanup_pending", self.meta(run_id)["rounds"][0])
        rc, ev = self.run_cli("release", "--run", run_id, "--marker", "m1")   # 幂等
        self.assertEqual((rc, ev[-1].get("already")), (0, True), ev)

    # ------------------------------------------------------------------ 已移除的执行方（opencode 只读审核）

    def test_review_run_of_a_removed_adapter_is_not_handed_to_a_new_worker(self):
        """旧的 opencode 审核 run，执行方名 deepseek 现在配给了别的执行方：不能续接，也不挡住新话题。"""
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "codex,deepseek",
                              "--adapter", "deepseek=codex", "--bin", f"deepseek={tb.FAKE}")
        self.assertEqual(rc, 0, ev)
        run_id, _ = self.seed_opencode_review_run(worker="deepseek")
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", "a")
        item = next(r for r in ev[-1]["runs"] if r["run_id"] == run_id)
        self.assertEqual((item["resumable"], item["not_resumable"]["reason"]), (False, "adapter_removed"))
        rc, ev = self.resume(run_id)
        self.assertEqual((rc, ev[-1]["code"], ev[-1]["reason"]), (2, "unsupported_task", "adapter_removed"), ev)
        self.assertFalse(os.path.exists(self.log))
        rc, ev = self.send("--worker", "deepseek", session="a")
        self.assertEqual((rc, ev[0]["event"]), (0, "accepted"), ev)
        self.assertNotEqual(ev[0]["run_id"], run_id)

    # ------------------------------------------------------------------ 当前配置里执行方没了或改绑了

    def add_codex_worker(self, name="deepseek"):
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", f"codex,{name}",
                              "--adapter", f"{name}=codex", "--bin", f"{name}={tb.FAKE}")
        self.assertEqual(rc, 0, ev)

    def find_item(self, run_id, session="s1"):
        rc, ev = self.run_cli("find", "--host", "claude", "--host-session", session)
        self.assertEqual(rc, 0, ev)
        return ev[-1], next(r for r in ev[-1]["runs"] if r["run_id"] == run_id)

    def test_find_does_not_recommend_a_run_whose_worker_was_removed(self):
        self.add_codex_worker()
        rc, ev = self.send("--worker", "deepseek")
        run_id = ev[0]["run_id"]
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--remove-worker", "deepseek")
        self.assertEqual(rc, 0, ev)
        out, item = self.find_item(run_id)
        self.assertEqual((item["resumable"], item["not_resumable"]["reason"]), (False, "worker_missing"))
        self.assertIsNone(out["run_id"])
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "unknown_worker"), ev)

    def test_same_name_rebound_to_another_adapter_is_not_resumable_and_does_not_block(self):
        self.add_codex_worker()
        rc, ev = self.send("--worker", "deepseek")
        run_id = ev[0]["run_id"]
        fake_dsh = os.path.join(tb.ROOT, "tests", "fake_dsh.py")
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "deepseek",
                              "--adapter", "deepseek=dsh", "--bin", f"deepseek={fake_dsh}")
        self.assertEqual(rc, 0, ev)
        out, item = self.find_item(run_id)
        self.assertEqual((item["resumable"], item["not_resumable"]["reason"]), (False, "worker_changed"))
        self.assertIsNone(out["run_id"])
        rc, ev = self.send("--worker", "deepseek", "--host", "claude")   # 同一对话：旧绑定不挡新话题
        self.assertEqual(ev[0]["event"], "accepted", ev)
        self.assertNotEqual(ev[0]["run_id"], run_id)

    def test_record_with_malformed_fields_is_listed_and_refused_without_traceback(self):
        rc, ev = self.send()                                    # 同一对话里一条正常的 codex 审核
        good = ev[0]["run_id"]
        bad, meta = self.seed_opencode_review_run(worker="deepseek", run_id="20261128-090000-坏记录-0a0b0c")
        meta.update(task=["review"], adapter={"x": 1})
        self.save_meta(bad, meta)
        self.bind(bad, "deepseek", "review", session="s1")
        out, item = self.find_item(bad)
        self.assertEqual((item["resumable"], item["not_resumable"]["reason"]), (False, "data_corrupt"))
        self.assertEqual(out["run_id"], good)                  # 正常的那条照样能找回
        rc, ev = self.run_cli("resume", "--run", bad, "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        rc, ev = self.send("--new")
        self.assertEqual(ev[0]["event"], "accepted", ev)

    def test_record_without_a_worker_name_is_corrupt_and_never_falls_back_to_the_default(self):
        """worker 缺失 / null / 空字符串：不能退回默认执行方去续接别人的会话；find 照样列出。"""
        for i, change in enumerate((lambda m: m.pop("worker"), lambda m: m.update(worker=None),
                                    lambda m: m.update(worker=""), lambda m: m.update(worker="  "))):
            run_id, meta = self.seed_opencode_review_run(worker="codex", run_id=f"20261128-09000{i}-无名-0a0b0{i}")
            meta.update(adapter="codex", agent="codex")      # 和默认执行方同一种实现：最容易被误接
            change(meta)
            self.save_meta(run_id, meta)
            self.bind(run_id, "codex", "review", session=f"w{i}")
            out, item = self.find_item(run_id, session=f"w{i}")
            self.assertEqual((item["resumable"], item["not_resumable"]["reason"]), (False, "data_corrupt"))
            # 版本探测会失败（version_probe_failed）：拿到 data_corrupt 说明在探测默认执行方之前就拒绝了
            rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", f"w{i}",
                                  env={"FAKE_CODEX_VERSION": "not a version"})
            self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        self.assertFalse(os.path.exists(self.log))           # 默认执行方一次都没被启动

    # ------------------------------------------------------------------ 旧配置

    def add_opencode_worker(self, default_for_claude=True):
        path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"]["deepseek-oc"] = {"adapter": "opencode", "agent": "opencode", "bin": tb.FAKE}
        if default_for_claude:
            cfg["default_worker_by_host"] = {"claude": "deepseek-oc"}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        return path

    def test_leftover_opencode_worker_is_reported_and_can_be_removed(self):
        path = self.add_opencode_worker()
        rc, ev = self.run_cli("doctor")
        self.assertEqual(rc, 1, ev)
        self.assertTrue(any("--remove-worker" in p for p in ev[-1]["problems"]), ev[-1]["problems"])
        rc, ev = self.run_cli("send", "--level", "review", "--host", "claude", "--project", self.project,
                              "--request-file", self.req, "--host-session", "s1")   # 按主窗口默认走到 deepseek-oc
        self.assertEqual((rc, ev[-1]["code"]), (2, "unknown_adapter"), ev)
        rc, ev = self.run_cli("setup", "--non-interactive", "--force")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_config"), ev)
        self.assertIn("--remove-worker deepseek-oc", ev[-1]["message"])
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--remove-worker", "deepseek-oc")
        self.assertEqual(rc, 0, ev)
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertNotIn("deepseek-oc", cfg["workers"])
        self.assertEqual(cfg["default_worker_by_host"], {})      # 退回全局默认执行方
        rc, ev = self.run_cli("doctor")
        self.assertEqual((rc, ev[-1]["ok"]), (0, True), ev)

    def test_only_opencode_worker_named_deepseek_is_rebound_to_dsh_in_one_step(self):
        """旧配置只有一个叫 deepseek 的 OpenCode 执行方、也是默认执行方：按文档一条命令改绑到 dsh。"""
        path = self.env["AGENT_BRIDGE_CONFIG"]
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["workers"] = {"deepseek": {"adapter": "opencode", "agent": "opencode", "bin": tb.FAKE}}
        cfg["default_worker"] = "deepseek"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        fake_dsh = os.path.join(tb.ROOT, "tests", "fake_dsh.py")
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--workers", "deepseek",
                              "--adapter", "deepseek=dsh", "--bin", f"deepseek={fake_dsh}")
        self.assertEqual(rc, 0, ev)
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual((cfg["workers"]["deepseek"]["adapter"], cfg["default_worker"]), ("dsh", "deepseek"))
        rc, ev = self.run_cli("doctor")
        self.assertEqual((rc, ev[-1]["ok"]), (0, True), ev)

    def test_removing_the_global_default_needs_a_new_default(self):
        path = self.add_opencode_worker(default_for_claude=False)
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["default_worker"] = "deepseek-oc"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--remove-worker", "deepseek-oc")
        self.assertEqual((rc, ev[-1]["code"]), (2, "bad_argument"), ev)
        self.assertIn("--default-worker", ev[-1]["message"])
        rc, ev = self.run_cli("setup", "--non-interactive", "--force", "--remove-worker", "deepseek-oc",
                              "--default-worker", "codex")
        self.assertEqual(rc, 0, ev)

    # ------------------------------------------------------------------ 只读审核仍用到的通用保护

    def test_rounds_dir_linked_outside_refuses_resume_and_writes_nothing_there(self):
        rc, ev = self.send()
        run_id = ev[0]["run_id"]
        outside = os.path.join(self.tmp, "outside")
        rounds = os.path.join(self.data, "runs", run_id, "rounds")
        shutil.move(rounds, outside)
        os.symlink(outside, rounds)
        before, calls = sorted(os.listdir(outside)), len(self.calls())
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        self.assertEqual(sorted(os.listdir(outside)), before)
        self.assertEqual(len(self.calls()), calls)

    def test_next_round_dir_linked_outside_refuses_resume(self):
        rc, ev = self.send()
        run_id = ev[0]["run_id"]
        outside = os.path.join(self.tmp, "outside")
        os.mkdir(outside)
        os.symlink(outside, os.path.join(self.data, "runs", run_id, "rounds", "02"))
        calls = len(self.calls())
        rc, ev = self.run_cli("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1")
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(len(self.calls()), calls)

    def test_paths_helpers(self):
        run = os.path.join(self.tmp, "run")
        os.makedirs(os.path.join(run, "rounds"))
        self.assertEqual(paths.check_inside(os.path.join(run, "rounds", "01"), run),
                         os.path.join(os.path.realpath(run), "rounds", "01"))
        os.symlink(self.tmp, os.path.join(run, "rounds", "02"))
        with self.assertRaises(BridgeError) as cm:
            paths.check_inside(os.path.join(run, "rounds", "02"), run)
        self.assertEqual(cm.exception.code, "data_corrupt")
        self.assertTrue(paths.same_dir(self.project, os.path.join(self.project, ".")))
        self.assertFalse(paths.same_dir(self.project, self.tmp))
        self.assertFalse(paths.same_dir(self.project, os.path.join(self.tmp, "missing")))


if __name__ == "__main__":
    unittest.main()
