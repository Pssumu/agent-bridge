"""0.6.1：能力登记与告知（V1.1）、权限级别显式指定（V1.2）。只读审核一档；历史记录的兼容见 test_history.py。全部用假 CLI。"""

import contextlib
import io
import json
import os
import platform
import sys
import unittest
from unittest import mock

import test_bridge as tb

sys.path.insert(0, os.path.join(tb.ROOT, "scripts"))
from agent_bridge import capabilities, cli, core  # noqa: E402
from agent_bridge.adapters import get_adapter  # noqa: E402

# 能力登记的证据来自 macOS / arm64 上的验收：别的平台上同样的派发会（正确地）显示“未验证”
ACCEPTED_PLATFORM = sys.platform == "darwin" and platform.machine() == "arm64"
on_accepted_platform = unittest.skipUnless(ACCEPTED_PLATFORM, "能力证据只在 macOS / arm64 上验收过")


def runs(data):
    root = os.path.join(data, "runs")
    return sorted(os.listdir(root)) if os.path.isdir(root) else []


class _Probe:
    def __init__(self, version):
        self.version = version


def ok(version):
    return {"status": "ok", "probe": _Probe(version)}


class Registry(unittest.TestCase):
    """capabilities.assess 本身：静态登记 + 平台 / 架构 / 版本 / 预检的动态条件。"""

    def adapter(self, kind):
        return get_adapter({"adapter": kind, "bin": "/nonexistent"})

    def assess(self, kind, level, version=None, **kw):
        a = self.adapter(kind)
        entry = capabilities.REGISTRY.get(a.name, {}).get(level) or {}
        kw.setdefault("platform", "darwin")
        kw.setdefault("machine", "arm64")
        return capabilities.assess(a, level, version=ok(version or entry.get("verified_on")), **kw)

    def test_every_registered_entry_covers_all_capabilities_with_known_states(self):
        for kind, levels in capabilities.REGISTRY.items():
            for level, entry in levels.items():
                self.assertIn(level, capabilities.LEVELS)
                self.assertEqual(set(entry["caps"]), set(capabilities.CAPS), (kind, level))
                self.assertTrue(entry["platforms"] and entry["arches"] and entry["verified_on"], (kind, level))
                for cap, (state, reason) in entry["caps"].items():
                    self.assertIn(state, capabilities.STATES, (kind, level, cap))
                    self.assertTrue(reason, (kind, level, cap))

    def test_registry_matches_level_caps_of_this_version(self):
        """本版只读审核的能力上限：能读，不能写，不开命令 / 命令联网 / 网页 / MCP / 原生 skill。"""
        self.assertEqual(list(capabilities.LEVELS), ["review"])
        self.assertEqual(set(capabilities.REGISTRY), {"codex", "claude", "dsh"})
        for kind, levels in capabilities.REGISTRY.items():
            for level, entry in levels.items():
                caps = {c: s for c, (s, _r) in entry["caps"].items()}
                for cap in ("write", "mcp", "native_skills", "exec_network", "web_tools", "exec"):
                    self.assertNotEqual(caps[cap], "available", (kind, level, cap))
                self.assertEqual((caps["read_project"], caps["read_outside"]), ("available", "available"), kind)

    def test_codex_review_reports_command_tool_and_web_search_as_unverified(self):
        res = self.assess("codex", "review")
        self.assertEqual(res["caps"]["exec"]["state"], "unverified")
        self.assertEqual(res["caps"]["web_tools"]["state"], "unverified")
        self.assertEqual(res["caps"]["write"]["state"], "closed")
        self.assertEqual(res["caps"]["read_outside"]["state"], "available")
        self.assertIn("未验证：执行命令、网页工具", res["line"])
        self.assertTrue(res["line"].startswith("codex · 只读审核 · "), res["line"])

    def test_evidence_mismatch_turns_available_and_closed_into_unverified(self):
        cases = [({"platform": "linux"}, "linux"), ({"machine": "x86_64"}, "x86_64"),
                 ({"version": "0.172.1"}, "0.172.1"),     # 同一发行线的新版本：版本门槛放行，但不是验收版本
                 ({"preflight": {"code": "sandbox_unverified"}}, "sandbox_unverified")]
        for kw, needle in cases:
            res = self.assess("codex", "review", **kw)   # Codex 只读审核的隔离是系统沙箱
            self.assertEqual({i["state"] for i in res["caps"].values()}, {"unverified"}, kw)
            self.assertIn(needle, res["caps"]["write"]["reason"], kw)
        # Claude 靠工具权限、不靠沙箱：沙箱预检的问题不影响它的证据
        res = self.assess("claude", "review", preflight={"code": "sandbox_unverified"})
        self.assertEqual(res["caps"]["write"]["state"], "closed")
        res = capabilities.assess(self.adapter("codex"), "review", platform="darwin", machine="arm64")
        self.assertEqual({i["state"] for i in res["caps"].values()}, {"unverified"})   # 没探测版本
        res = capabilities.assess(self.adapter("codex"), "review", static=True, platform="darwin", machine="arm64")
        self.assertEqual(res["caps"]["write"]["state"], "closed")    # 只给静态说明时不降级，但注明
        self.assertIn("静态登记", res["evidence"])

    def test_unregistered_combination_is_unverified_not_closed(self):
        saved = capabilities.REGISTRY.pop("dsh")
        try:
            res = self.assess("dsh", "review", version="0.2.2-rc.5")
        finally:
            capabilities.REGISTRY["dsh"] = saved
        self.assertEqual({i["state"] for i in res["caps"].values()}, {"unverified"})

    def test_requirements_refuse_instead_of_downgrading(self):
        res = self.assess("codex", "review")
        capabilities.check_requirements(res, ["read_outside"], stage="t")    # 可用：通过
        for req, rounds, cap in ((["exec"], None, "exec"), (["write"], None, "write"), ([], 2, "web_tools")):
            with self.assertRaises(capabilities.NeedsUser) as cm:
                capabilities.check_requirements(res, req, rounds, stage="t")
            self.assertEqual(cm.exception.code, "capability_unavailable")
            self.assertEqual(cm.exception.details["problems"][0]["capability"], cap)
            self.assertEqual(cm.exception.exit_code, 3)
        with self.assertRaises(capabilities.NeedsUser) as cm:
            capabilities.check_requirements(res, ["exec"], stage="t", persisted=["exec"])
        self.assertEqual(cm.exception.details["persisted"], ["exec"])
        self.assertIn("新开 run", cm.exception.message)

    def test_install_check_uses_the_same_evidence_conditions(self):
        self.assertTrue(capabilities.evidence_current("codex", "0.172.0", platform="darwin", machine="arm64"))
        for kw in ({"platform": "linux"}, {"machine": "x86_64"}):
            self.assertFalse(capabilities.evidence_current("codex", "0.172.0", **dict({"platform": "darwin",
                                                                                       "machine": "arm64"}, **kw)))
        self.assertFalse(capabilities.evidence_current("codex", "0.172.1", platform="darwin", machine="arm64"))
        self.assertFalse(capabilities.evidence_current("opencode", "1.19.6"))

    def test_outbound_note_follows_the_evidence(self):
        res = self.assess("codex", "review")
        self.assertNotIn("未验证", res["notes"]["client_outbound"])
        res = self.assess("codex", "review", version="0.172.1")
        self.assertIn("本轮未验证", res["notes"]["client_outbound"])

    def test_level_of_only_derives_for_records_without_level(self):
        self.assertEqual(capabilities.level_of({"task": "review"}), "review")
        self.assertEqual(capabilities.level_of({}), "review")
        for bad in ({"task": "implement", "level": "review"}, {"task": "review", "level": "strict-write"},
                    {"task": "review", "level": "native"}, {"task": "other"}, {"task": "review", "level": ["review"]},
                    {"task": "review", "level": {"a": 1}}, {"task": ["review"]}, {"task": {"x": 1}, "level": "review"}):
            with self.assertRaises(capabilities.BridgeError) as cm:
                capabilities.level_of(bad)
            self.assertEqual(cm.exception.code, "data_corrupt", bad)


class ReviewLevel(unittest.TestCase):
    """只读审核：级别必填、回执带能力、doctor 和 send / resume 的判定一致、能力要求每轮复核。
    只借用 test_bridge.Bridge 的夹具（不继承，免得把那边的用例再跑一遍）。"""
    setUp, tearDown, write = tb.Bridge.setUp, tb.Bridge.tearDown, tb.Bridge.write
    run_cli, send = tb.Bridge.run_cli, tb.Bridge.send

    def plain_send(self, *extra):
        return self.run_cli("send", "--project", self.project, "--request-file", self.req, "--host-session", "s1",
                            *extra)

    def meta(self, run_id):
        with open(os.path.join(self.data, "runs", run_id, "meta.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def edit_meta(self, run_id, fn):
        path = os.path.join(self.data, "runs", run_id, "meta.json")
        meta = self.meta(run_id)
        fn(meta)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)

    def resume_args(self, run_id, *extra):
        return ("resume", "--run", run_id, "--request-file", self.req, "--host-session", "s1", *extra)

    def test_send_without_level_needs_user_and_dispatches_nothing(self):
        rc, ev = self.plain_send()
        self.assertEqual((rc, ev[-1]["event"], ev[-1]["code"]), (3, "needs_user", "level_required"), ev)
        self.assertEqual(set(ev[-1]["levels"]), set(capabilities.LEVELS))
        self.assertIn("只读审核", ev[-1]["levels"]["review"])
        self.assertEqual(runs(self.data), [])
        self.assertFalse(os.path.exists(self.log))   # 执行方一次都没启动

    def test_task_alone_is_not_enough_and_must_match_level(self):
        rc, ev = self.plain_send("--task", "review")
        self.assertEqual((rc, ev[-1]["code"]), (3, "level_required"), ev)
        rc, out = self.plain_send("--level", "review", "--task", "implement")   # 写入任务 0.6.1 移除：参数就不认
        self.assertEqual(rc, 2, out)
        self.assertIn("invalid choice", out)
        self.assertEqual(runs(self.data), [])

    @on_accepted_platform
    def test_accepted_round_and_doctor_share_one_assessment(self):
        rc, ev = self.send()
        self.assertEqual(rc, 0, ev)
        acc = ev[0]
        self.assertEqual((acc["event"], acc["level"]), ("accepted", "review"))
        self.assertEqual(acc["capabilities"]["states"]["exec"], "unverified")
        self.assertEqual(acc["capabilities"]["states"]["mcp"], "closed")
        meta = self.meta(acc["run_id"])
        self.assertEqual(meta["level"], "review")
        rec = meta["rounds"][0]["capabilities"]
        self.assertEqual(rec["line"], acc["capabilities"]["line"])
        self.assertEqual(rec["caps"]["mcp"]["reason"], "本轮派发前已复查：全部 MCP 已关闭")
        self.assertEqual(rec["verified_on"], "0.172.0")
        rc, ev = self.run_cli("doctor")
        doc = ev[-1]["workers"]["codex"]["levels"]
        self.assertEqual(doc["review"]["line"], acc["capabilities"]["line"])
        self.assertEqual({c: i["state"] for c, i in doc["review"]["caps"].items()}, acc["capabilities"]["states"])
        self.assertEqual(set(doc), {"review"})

    def test_unconfirmed_sandbox_preflight_shows_in_doctor_and_receipt_alike(self):
        """Codex 沙箱预检原因不明地失败（不阻塞派发）：依赖沙箱的能力在 doctor 和回执里都是“未验证”。"""
        self.env["FAKE_SANDBOX_MODE"] = "other_fail"
        rc, ev = self.send()
        acc = ev[0]
        self.assertEqual(acc["event"], "accepted", ev)
        self.assertEqual(set(acc["capabilities"]["states"].values()), {"unverified"})
        rc, ev = self.run_cli("doctor")
        self.assertEqual(ev[-1]["workers"]["codex"]["levels"]["review"]["line"], acc["capabilities"]["line"])

    def test_required_capability_unavailable_refuses_before_accepted(self):
        for extra, cap in ((("--require", "exec"), "exec"), (("--network-rounds", "1"), "web_tools"),
                           (("--require", "write"), "write")):
            rc, ev = self.send(*extra)
            self.assertEqual((rc, ev[-1]["code"]), (3, "capability_unavailable"), ev)
            self.assertEqual(ev[-1]["problems"][0]["capability"], cap)
            self.assertFalse(any(e.get("event") == "accepted" for e in ev))
        self.assertFalse(os.path.exists(self.log))

    @on_accepted_platform
    def test_requirements_persist_and_are_rechecked_on_resume(self):
        rc, ev = self.send("--require", "read_outside")
        self.assertEqual(rc, 0, ev)
        run_id = ev[0]["run_id"]
        self.assertEqual(self.meta(run_id)["requirements"], {"require": ["read_outside"]})
        # 版本变了：跨发行线（照常放行）或同一发行线的补丁版本（版本门槛也认），能力证据都失效 → 拒绝，不悄悄降级
        for version in ("codex-cli 0.173.0", "codex-cli 0.172.1"):
            self.env["FAKE_CODEX_VERSION"] = version
            rc, ev = self.run_cli(*self.resume_args(run_id))
            self.assertEqual((rc, ev[-1]["code"]), (3, "capability_unavailable"), (version, ev))
            self.assertEqual(ev[-1]["problems"][0]["state"], "unverified")
            self.assertEqual(ev[-1]["persisted"], ["read_outside"])   # 首轮登记的：续接去不掉
        self.env.pop("FAKE_CODEX_VERSION")
        rc, ev = self.run_cli(*self.resume_args(run_id))
        self.assertEqual((rc, ev[0]["round"]), (0, 2), ev)

    def inproc(self, *argv, patches=()):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.ExitStack() as stack, \
                contextlib.redirect_stdout(buf):
            for p in patches:
                stack.enter_context(p)
            rc = cli.main(list(argv))
        return rc, [json.loads(line) for line in buf.getvalue().splitlines() if line.startswith("{")]

    @on_accepted_platform
    def test_resume_merges_requirements_from_the_record_reread_under_lock(self):
        """加锁前后之间别的续接登记了新要求：以持锁重读的记录为准合并，不抹掉它。"""
        rc, ev = self.send("--require", "read_outside")
        run_id = ev[0]["run_id"]
        real = core._check_adapter

        def check_then_other_resume_commits(adapter):
            out = real(adapter)
            self.edit_meta(run_id, lambda m: m.update(requirements={"require": ["read_outside", "read_project"]}))
            return out
        rc, ev = self.inproc(*self.resume_args(run_id), patches=[
            mock.patch.object(core, "_check_adapter", side_effect=check_then_other_resume_commits)])
        self.assertEqual(rc, 0, ev)
        self.assertEqual(self.meta(run_id)["requirements"]["require"], ["read_outside", "read_project"])

    def test_unaccepted_platform_refuses_structured_requirements_end_to_end(self):
        """在验收平台之外（这里把平台和架构改成 Linux / x86_64）：普通派发照常，回执里全是“未验证”，--require 被拒。"""
        patches = [mock.patch.object(capabilities.sys, "platform", "linux"),
                   mock.patch.object(capabilities._platform, "machine", return_value="x86_64")]
        rc, ev = self.inproc("send", "--level", "review", "--project", self.project, "--request-file", self.req,
                             "--host-session", "lx", "--require", "read_outside", patches=patches)
        self.assertEqual((rc, ev[-1]["code"]), (3, "capability_unavailable"), ev)
        self.assertIn("linux", ev[-1]["problems"][0]["reason"])
        rc, ev = self.inproc("send", "--level", "review", "--project", self.project, "--request-file", self.req,
                             "--host-session", "lx", patches=patches)
        self.assertEqual(ev[0]["event"], "accepted", ev)
        self.assertEqual(set(ev[0]["capabilities"]["states"].values()), {"unverified"})

    @on_accepted_platform
    def test_requirement_added_on_resume_is_persisted_too(self):
        rc, ev = self.send()
        run_id = ev[0]["run_id"]
        rc, ev = self.run_cli(*self.resume_args(run_id, "--require", "read_project"))
        self.assertEqual(rc, 0, ev)
        self.env["FAKE_CODEX_VERSION"] = "codex-cli 0.172.1"
        rc, ev = self.run_cli(*self.resume_args(run_id))
        self.assertEqual((rc, ev[-1]["code"], ev[-1]["persisted"]), (3, "capability_unavailable", ["read_project"]), ev)
        self.assertIn("已登记", ev[-1]["message"])
        self.assertIn("send --new --level review", ev[-1]["message"])

    def test_record_with_conflicting_level_and_task_is_refused(self):
        rc, ev = self.send()
        run_id = ev[0]["run_id"]
        self.edit_meta(run_id, lambda m: m.update(level="strict-write"))
        before = self.meta(run_id)
        rc, ev = self.run_cli(*self.resume_args(run_id))
        self.assertEqual((rc, ev[-1]["code"]), (2, "data_corrupt"), ev)
        self.assertEqual(self.meta(run_id), before)

    def test_resume_keeps_run_level(self):
        rc, ev = self.send()
        run_id = ev[0]["run_id"]
        rc, ev = self.run_cli(*self.resume_args(run_id, "--level", "review"))
        self.assertEqual((rc, ev[0]["level"]), (0, "review"), ev)
        rc, ev = self.run_cli(*self.resume_args(run_id))   # 不写 --level：沿用 run 的级别
        self.assertEqual((rc, ev[0]["level"]), (0, "review"), ev)


if __name__ == "__main__":
    unittest.main()
