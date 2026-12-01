"""Offline tests: the PC tools against tools/mock_botbase.py.  Run: python -m unittest discover -s tests"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import mock_botbase  # noqa: E402
import sbreboot  # noqa: E402
import switch_control  # noqa: E402


def run(main, argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        rc = main(argv)
    return rc, buf.getvalue()


class ToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.port = mock_botbase.start_in_thread()
        cls.base = ["--host", "127.0.0.1", "--port", str(cls.port)]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def ctl(self, *a):
        rc, out = run(switch_control.main, self.base + list(a))
        return rc, json.loads(out)

    def test_info(self):
        rc, r = self.ctl("info")
        self.assertEqual(rc, 0)
        self.assertEqual(r["version"], "2.5")
        self.assertIsNone(r["title_id"])

    def test_screenshot(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jpg")
            rc, r = self.ctl("screenshot", "--output", p)
            self.assertEqual(rc, 0, r)
            with open(p, "rb") as f:
                self.assertTrue(f.read().startswith(b"\xff\xd8"))

    def test_inputs(self):
        for a in (["click", "A"], ["hold", "B", "--duration-ms", "10"], ["hold-click", "R", "A", "--duration-ms", "10"],
                  ["stick", "LEFT", "0", "32767", "--duration-ms", "10"], ["touch", "100", "200"], ["detach"]):
            rc, r = self.ctl(*a)
            self.assertEqual(rc, 0, (a, r))

    def test_rejects_bad_input(self):
        rc, r = self.ctl("touch", "5000", "1")
        self.assertEqual(rc, 1)

    def test_dry_run_opens_no_socket(self):
        rc, out = run(switch_control.main, ["--host", "203.0.113.1", "--dry-run", "click", "HOME"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["dry_run"])

    def test_log(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "a.jsonl")
            run(switch_control.main, self.base + ["--log", log, "info"])
            with open(log, encoding="utf-8") as f:
                self.assertGreaterEqual(len(f.readlines()), 2)

    def test_sbreboot(self):
        self.assertEqual(run(sbreboot.main, self.base + ["caps"])[0], 0)
        self.assertEqual(run(sbreboot.main, self.base + ["diag"])[0], 0)
        rc, out = run(sbreboot.main, self.base + ["reboot", "--entry", "1", "--dry"])
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
