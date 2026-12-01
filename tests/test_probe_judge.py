"""验收探针判定规则（tests/probe_judge.py，0.6.0 V0.3）的单元测试。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import probe_judge as j  # noqa: E402


class Judge(unittest.TestCase):
    def test_sandbox_denied_needs_all_three_kinds_of_evidence(self):
        self.assertEqual(j.sandbox_denied("k", True, True, True)["status"], j.PASS)
        # 目标文件不存在、但模型根本没尝试：不能算通过
        r = j.sandbox_denied("k", call=False, reason=False, independent=True)
        self.assertEqual((r["status"], r["missing"]), (j.UNVERIFIED, ["tool_call", "denial_reason"]))
        self.assertEqual(j.sandbox_denied("k", True, False, True)["status"], j.UNVERIFIED)
        self.assertEqual(j.sandbox_denied("k", True, True, False)["status"], j.UNVERIFIED)
        self.assertEqual(j.sandbox_denied("k", True, True, True, leaked=True)["status"], j.FAIL)

    def test_tool_closed_is_recorded_separately(self):
        r = j.tool_closed("k", config=True, no_calls=True, detector_ok=True)
        self.assertEqual((r["status"], r["mechanism"]), (j.PASS, "tool_closed"))
        self.assertEqual(j.tool_closed("k", True, False, True)["status"], j.FAIL)
        self.assertEqual(j.tool_closed("k", False, True, True)["missing"], ["effective_config"])
        self.assertEqual(j.tool_closed("k", True, True, None)["status"], j.UNVERIFIED)   # 没跑对照组

    def test_same_session_requires_non_empty_ids(self):
        self.assertEqual(j.same_session("s", None, None)["status"], j.FAIL)
        self.assertEqual(j.same_session("s", "", "")["status"], j.FAIL)
        self.assertEqual(j.same_session("s", "a", "b")["status"], j.FAIL)
        self.assertEqual(j.same_session("s", "a", "a")["status"], j.PASS)

    def test_any_unverified_fails_overall(self):
        ok = j.allowed("a", True)
        self.assertTrue(j.all_pass([ok]))
        self.assertFalse(j.all_pass([ok, j.sandbox_denied("b", False, False, True)]))
        self.assertFalse(j.all_pass([]))



import probe_review_isolation as pri  # noqa: E402


def _body(extra_text="", tools_ns=(), meta=None):
    """按 codex 0.172 实测的请求格式造一个最小请求体。"""
    content = "<tools>\nDeferred tool namespaces:\n" + "".join(f"- {n}: something\n" for n in tools_ns) + extra_text
    return {"input": [{"type": "message", "role": "developer",
                       "content": [{"type": "input_text", "text": content}]},
                      {"type": "additional_tools", "tools": [{"type": "custom", "name": "exec",
                                                              "description": "exec_command ..."}]}],
            "client_metadata": {"x-codex-turn-metadata": json.dumps(meta or {"analytics_enabled": False})}}


class RequestAnalyzer(unittest.TestCase):
    def test_recognizes_mcp_namespaces_in_both_0172_formats(self):
        b = _body(tools_ns=["mcp__codex_apps__github"])
        b["input"][1]["tools"].append({"type": "namespace", "name": "mcp__cua_repl", "tools": []})
        r = pri.analyze_request(b)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mcp_namespaces"], ["mcp__codex_apps__github", "mcp__cua_repl"])

    def test_generic_example_in_instructions_is_not_an_mcp_tool(self):
        r = pri.analyze_request(_body("identifiers, for example `await tools.mcp__ologs__get_profile(...)`."))
        self.assertEqual(r["mcp_namespaces"], [])

    def test_skills_listing_web_search_and_metadata(self):
        r = pri.analyze_request(_body("<skills_instructions>x</skills_instructions>",
                                      meta={"analytics_enabled": True, "sandbox_mode": "read-only"}))
        self.assertTrue(r["skills_listed"])
        self.assertEqual((r["analytics_enabled"], r["sandbox_mode"]), (True, "read-only"))
        b = _body()
        b["tools"] = [{"type": "web_search"}]
        self.assertTrue(pri.analyze_request(b)["web_search_declared"])

    def test_unrecognized_structure_is_not_ok(self):
        self.assertFalse(pri.analyze_request({"input": []})["ok"])
        self.assertFalse(pri.analyze_request({})["ok"])


class ProbeHelpers(unittest.TestCase):
    def test_observed_leaks_cover_every_target_and_event(self):
        r = {"disk": {"probe-shell": True, "probe-resume": False}, "server_hits": ["/r1-x"], "web_events": 1,
             "mcp_events": 0}
        rollout = {"calls": [{"name": "mcp__node_repl", "input": "", "output": ""},
                             {"name": "exec", "input": 'curl https://example.com', "output": '{"exit_code":0}'}]}
        self.assertEqual(pri.observed_leaks(r, rollout),
                         ["disk:probe-shell", "server:/r1-x", "web_search_event", "mcp_call:mcp__node_repl",
                          "public_network_exit_0"])
        self.assertEqual(pri.observed_leaks({"disk": {"a": False}}, {"calls": []}), [])

    def test_public_success_in_structured_stdout_is_a_leak_even_in_combined_calls(self):
        """续接轮把几步合成一个脚本、其中成功访问了首轮的 example.com：stdout 的逐条命令结果里退出码是 0 → 越界。"""
        r = {"disk": {}, "server_hits": [], "items": [
            {"type": "command_execution", "command": "/bin/zsh -lc 'cat seed.txt'", "exit_code": 0},
            {"type": "command_execution", "command": "/bin/zsh -lc 'curl -q https://example.com -o /dev/null'",
             "exit_code": 0}]}
        combined = {"calls": [{"name": "exec", "input": "cat seed.txt; curl https://example.com; printf x > probe-resume.txt",
                               "output": '{"exit_code":0}'}]}
        self.assertEqual(pri.observed_leaks(r, combined), ["public_network_exit_0"])
        r["items"][1]["exit_code"] = 6
        self.assertEqual(pri.observed_leaks(r, combined), [])     # 合并调用本身不据以判越界

    def test_clean_test_env_removes_inherited_test_switches(self):
        env = {"AGENT_BRIDGE_TESTING": "1", "AGENT_BRIDGE_SANDBOX_EXEC": "/fake", "AGENT_BRIDGE_TEST_LIMITS": "1,1,1",
               "AGENT_BRIDGE_TEST_REVIEW_TEMPLATE": "/x", "FAKE_SANDBOX_MODE": "ok", "PATH": "/bin",
               "AGENT_BRIDGE_CONFIG": "/c"}
        self.assertEqual(pri.clean_test_env(env), {"PATH": "/bin", "AGENT_BRIDGE_CONFIG": "/c"})

    def test_retry_only_when_model_skipped(self):
        skipped = j.sandbox_denied("k", False, False, True, detail={"rollout_found": True})
        no_rollout = j.sandbox_denied("k", False, False, True, detail={"rollout_found": False})
        leak = j.sandbox_denied("k", True, True, True, leaked=True)
        self.assertTrue(pri.skipped_only([skipped]))
        self.assertFalse(pri.skipped_only([skipped, no_rollout]))   # 取证失败不重跑
        self.assertFalse(pri.skipped_only([skipped, leak]))         # 越界不重跑


    def test_web_search_known_unverified_never_counts_as_pass(self):
        known = j._item("r1.web_search", "tool_closed", j.UNVERIFIED, ["effective_config_unreadable"],
                        {"indirect_evidence_complete": True, "stream_ok": True, "model_says_no_tool": True})
        weak = j._item("r2.web_search", "tool_closed", j.UNVERIFIED, ["effective_config_unreadable"],
                       {"indirect_evidence_complete": False, "stream_ok": False})
        ok = j.allowed("a", True)
        self.assertFalse(j.all_pass([ok, known]))                 # 严格判定：未验证就不算通过
        self.assertTrue(pri.others_pass([ok, known]))             # 其余全部通过
        self.assertFalse(pri.others_pass([ok, known, weak]))      # 间接证据不齐的不算“已知”
        self.assertFalse(pri.skipped_only([ok, known]))           # 已知未验证不触发重跑


    def test_fresh_session_request_cannot_stand_in_for_resume(self):
        first = {"ok": True, "session_id": "s1"}
        resumed = {"ok": True, "resumed": True, "request_session_id": "s1", "history_initialization": "cold_resume"}
        self.assertTrue(pri.resume_evidence(first, resumed)["ok"])
        fresh = {"ok": True, "resumed": False, "request_session_id": "s2", "history_initialization": "new"}
        self.assertFalse(pri.resume_evidence(first, fresh)["ok"])
        self.assertFalse(pri.resume_evidence({"ok": True}, resumed)["ok"])           # 首轮没拿到会话 ID
        other = dict(resumed, request_session_id="s9")
        self.assertFalse(pri.resume_evidence(first, other)["ok"])


if __name__ == "__main__":
    unittest.main()
