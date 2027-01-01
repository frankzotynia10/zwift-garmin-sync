"""Checks how the app decides between online and offline. Uses temp files only.

    python tests/test_zwift_mode.py
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync_common as sc

PLAIN = "# Copyright Microsoft\n#\t127.0.0.1 localhost\n"
REDIRECT = PLAIN + "127.0.0.1 us-or-rly101.zwift.com\n"


class ZwiftMode(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.saved = sc.LIVE_HOSTS, dict(sc.CFG)
        sc.LIVE_HOSTS = os.path.join(self.dir, "hosts")
        for m in ("online", "offline"):
            sc.CFG[f"hosts_{m}"] = os.path.join(self.dir, f"hosts.{m}")

    def tearDown(self) -> None:
        sc.LIVE_HOSTS = self.saved[0]
        sc.CFG.update(self.saved[1])

    def write(self, name: str, text: str) -> None:
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(text)

    def test_no_copies_is_online(self) -> None:
        self.write("hosts", PLAIN)
        self.assertEqual(sc.zwift_mode(), "online")

    def test_no_copies_but_commented_zwift_line_is_online(self) -> None:
        self.write("hosts", PLAIN + "# 127.0.0.1 secure.zwift.com\n")
        self.assertEqual(sc.zwift_mode(), "online")

    def test_no_copies_but_redirected_is_not_online(self) -> None:
        self.write("hosts", REDIRECT)
        self.assertEqual(sc.zwift_mode(), "unknown")

    def test_copies_decide_when_present(self) -> None:
        self.write("hosts.online", PLAIN)
        self.write("hosts.offline", REDIRECT)
        for live, want in ((PLAIN, "online"), (REDIRECT, "offline"), (PLAIN + "10.0.0.1 nas\n", "unknown")):
            self.write("hosts", live)
            self.assertEqual(sc.zwift_mode(), want)

    def test_one_copy_missing_still_compares(self) -> None:
        self.write("hosts.offline", REDIRECT)
        self.write("hosts", PLAIN)
        self.assertEqual(sc.zwift_mode(), "unknown")

    def test_switch_refuses_without_the_copy(self) -> None:
        self.write("hosts", PLAIN)
        ok, _ = sc.switch_zwift_mode("offline")
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
