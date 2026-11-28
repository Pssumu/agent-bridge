"""第三期第 3 步：观测工具（沙箱拒绝日志）。运行：python3 -m unittest tests.test_observe -v"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent_bridge import observe     # noqa: E402
from test_seatbelt import USABLE, WHY  # noqa: E402


class Parsing(unittest.TestCase):
    def test_parse_messages(self):
        self.assertEqual(observe.parse("Sandbox: bash(66178) deny(1) file-write-create /private/tmp/x y"),
                         {"process": "bash", "pid": 66178, "operation": "file-write-create",
                          "target": "/private/tmp/x y", "count": 1})
        self.assertEqual(observe.parse("3 duplicate reports for Sandbox: node(9) deny(1) mach-lookup com.apple.x")
                         ["count"], 3)
        self.assertEqual(observe.parse("Sandbox: opencode helper(12) deny(1) network-outbound")["target"], "")
        self.assertEqual(observe.parse("Sandbox: opencode helper(12) deny(1) sysctl-read hw.x")["process"],
                         "opencode helper")
        self.assertIsNone(observe.parse("something else"))

    def test_summarize_filters_and_groups(self):
        ev = [dict(observe.parse("Sandbox: a(1) deny(1) file-write-data /x"), at=10),
              dict(observe.parse("2 duplicate report for Sandbox: a(1) deny(1) file-write-data /x"), at=11),
              dict(observe.parse("Sandbox: b(2) deny(1) mach-lookup svc"), at=12),
              dict(observe.parse("Sandbox: a(1) deny(1) file-write-data /old"), at=1)]
        rows = observe.summarize(ev, since=5)
        self.assertEqual(rows[0], {"operation": "file-write-data", "target": "/x", "count": 3, "processes": ["a"]})
        self.assertEqual([r["target"] for r in observe.summarize(ev, since=5, processes={"b"})], ["svc"])
        self.assertEqual(observe.summarize(ev, since=5, exclude_targets=("/x",))[0]["target"], "svc")


@unittest.skipUnless(USABLE, WHY)
class Calibration(unittest.TestCase):
    def test_known_denial_is_seen(self):
        watcher = observe.DenialWatcher().start()
        try:
            self.assertTrue(watcher.calibrate(), "日志里没看到校准用的拒绝记录：观测通路不可用")
        finally:
            watcher.stop(settle=0)


if __name__ == "__main__":
    unittest.main()
