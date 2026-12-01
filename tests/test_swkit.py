"""Offline tests: swkit + jpegdc against tools/mock_botbase.py.  Run: python -m unittest discover -s tests"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import jpegdc  # noqa: E402
import mock_botbase  # noqa: E402
import swkit  # noqa: E402

DATA = os.path.join(HERE, "data")


def run(argv, env=None):
    buf = io.StringIO()
    old = dict(os.environ)
    os.environ.update(env or {})
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = swkit.main(argv)
    finally:
        os.environ.clear()
        os.environ.update(old)
    return rc, json.loads(buf.getvalue())


def grid(fill=(235, 235, 235)):
    return bytearray(bytes(fill) * (160 * 90))


def paint(g, x0, y0, x1, y1, rgb):
    for y in range(y0 // 8, (y1 + 7) // 8):
        for x in range(x0 // 8, (x1 + 7) // 8):
            i = (y * 160 + x) * 3
            g[i:i + 3] = bytes(rgb)


class DecoderTest(unittest.TestCase):
    def check(self, name, max_mean):
        w, h, rgb = jpegdc.decode(open(os.path.join(DATA, name + ".jpg"), "rb").read())
        ref = open(os.path.join(DATA, name + ".ref.rgb"), "rb").read()   # ffmpeg area downscale = exact 8x8 means
        self.assertEqual((w, h, len(rgb)), (160, 90, len(ref)))
        mean = sum(abs(a - b) for a, b in zip(rgb, ref)) / len(ref)
        self.assertLess(mean, max_mean, name)

    def test_444(self):
        self.check("testsrc_444", 0.5)

    def test_422(self):
        self.check("testsrc_422", 0.5)

    def test_420(self):
        self.check("testsrc_420", 3.0)   # chroma is 16x16 there, the reference averages full-res chroma

    def test_rejects_garbage(self):
        with self.assertRaises(jpegdc.JpegError):
            jpegdc.decode(b"not a jpeg")


class ClassifierTest(unittest.TestCase):
    def test_home_tile(self):
        g = grid()
        paint(g, 107 + 270, 184, 107 + 270 + 256, 191, (0x87, 0xC3, 0xC3))   # cyan outline above tile 1
        st = swkit.classify(160, 90, bytes(g))
        self.assertEqual((st["screen"], st["tile"]), ("home", 1))

    def test_home_no_tile(self):
        self.assertEqual(swkit.classify(160, 90, bytes(grid()))["tile"], None)

    def test_hbmenu(self):
        g = grid((0xE9, 0xEC, 0xF1))
        paint(g, 0, 640, 1280, 720, (0x26, 0x98, 0xBD))
        self.assertEqual(swkit.classify(160, 90, bytes(g))["screen"], "hbmenu")

    def test_netloader_dialog(self):
        g = grid((0x8E, 0x8F, 0x93))
        paint(g, 250, 210, 1030, 510, (0xE9, 0xEC, 0xF1))
        paint(g, 0, 640, 1280, 720, (0x17, 0x5B, 0x72))
        self.assertEqual(swkit.classify(160, 90, bytes(g))["screen"], "dialog")

    def test_start(self):
        g = grid((0xEB, 0xEB, 0xEB))
        paint(g, 0, 0, 370, 720, (0x23, 0x23, 0x23))
        paint(g, 0, 230, 330, 410, (0xA7, 0x07, 0x13))   # red eShop tile in the left column
        self.assertEqual(swkit.classify(160, 90, bytes(g))["screen"], "start")

    def test_dark(self):
        self.assertEqual(swkit.classify(160, 90, bytes(grid((0, 0, 0))))["screen"], "dark")

    def test_hash(self):
        a = swkit.dhash(160, 90, bytes(grid()))
        g = grid()
        paint(g, 640, 0, 1280, 720, (0, 0, 0))   # light -> dark edge sets dHash bits
        self.assertGreater(swkit.hamming(a, swkit.dhash(160, 90, bytes(g))), 0)
        self.assertEqual(swkit.hamming(a, a), 0)


class KitTest(unittest.TestCase):
    stock = False

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        jpeg = open(os.path.join(DATA, "testsrc_420.jpg"), "rb").read()
        cls.srv, cls.port = mock_botbase.start_in_thread(jpeg=jpeg, stock=cls.stock, sd=os.path.join(cls.tmp, "sd"))
        os.makedirs(os.path.join(cls.tmp, "sd"), exist_ok=True)
        cls.env = {"SWITCH_KIT_STATE": os.path.join(cls.tmp, "state"), "SWITCH_OWNER": "tester"}
        cls.base = ["--host", "127.0.0.1", "--port", str(cls.port)]
        swkit._NO_EXT.clear()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def sw(self, *a, env=None):
        e = dict(self.env)
        e.update(env or {})
        return run(self.base + list(a), e)

    def test_info(self):
        rc, r = self.sw("info")
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["kit"], not self.stock)
        self.assertIsNone(r["title_id"])

    def test_shot_and_grid(self):
        p = os.path.join(self.tmp, "s.jpg")
        rc, r = self.sw("shot", p)
        self.assertEqual(rc, 0, r)
        self.assertTrue(open(p, "rb").read().startswith(b"\xff\xd8"))
        rc, r = self.sw("grid", os.path.join(self.tmp, "g.png"))
        self.assertEqual((rc, r["w"], r["h"]), (0, 160, 90), r)
        rc, r = self.sw("pixel", "0", "0", "1279", "719")
        self.assertEqual(rc, 0, r)
        self.assertEqual(len(r["points"]), 2)

    def test_screen_and_wait(self):
        rc, r = self.sw("screen")
        self.assertEqual(rc, 0, r)
        self.assertIn(r["screen"], ("dark", "other"))   # testsrc2 is mostly dark
        rc, r = self.sw("wait", "--hash", r["hash"], "--timeout", "3")
        self.assertEqual((rc, r["matched"]), (0, "hash"), r)
        rc, r = self.sw("wait", "--screen", "home", "--timeout", "1")
        self.assertEqual(rc, swkit.EXIT_TIMEOUT, r)

    def test_inputs(self):
        mock_botbase.State.inputs.clear()
        for a in (["press", "B"], ["press", "A", "--with-held", "R", "--hold", "10"], ["press", "ZR", "--times", "3", "--gap", "10"],
                  ["stick", "LEFT", "0", "32767", "--ms", "10"], ["touch", "100", "200"], ["touch", "1", "1", "50", "50"]):
            rc, r = self.sw(*a)
            self.assertEqual(rc, 0, (a, r))
        self.assertIn("press R", mock_botbase.State.inputs)
        self.assertIn("release R", mock_botbase.State.inputs)
        self.assertIn("setStick LEFT 0 0", mock_botbase.State.inputs)
        self.assertEqual(mock_botbase.State.inputs.count("click ZR"), 3)

    def test_rejects_bad_input(self):
        rc, r = self.sw("touch", "5000", "1")
        self.assertEqual(rc, swkit.EXIT_USAGE)

    def test_lease_blocks_others(self):
        rc, r = self.sw("lease", "take", "--tag", "t", env={"SWITCH_OWNER": "other"})
        self.assertEqual(rc, 0, r)
        try:
            rc, r = self.sw("press", "B")
            self.assertEqual(rc, swkit.EXIT_BUSY, r)
        finally:
            self.sw("lease", "release", env={"SWITCH_OWNER": "other"})
        rc, r = self.sw("press", "B")
        self.assertEqual(rc, 0, r)

    def test_alert_blocks(self):
        cfg = {"name": "127.0.0.1"}
        os.environ["SWITCH_KIT_STATE"] = self.env["SWITCH_KIT_STATE"]
        try:
            swkit.write_alert(cfg, "test")
        finally:
            del os.environ["SWITCH_KIT_STATE"]
        rc, r = self.sw("press", "B")
        self.assertEqual(rc, swkit.EXIT_BUSY, r)
        rc, r = self.sw("alert", "--clear")
        self.assertTrue(r["cleared"])
        rc, r = self.sw("press", "B")
        self.assertEqual(rc, 0, r)


class KitOnlyTest(KitTest):
    def test_sysinfo(self):
        rc, r = self.sw("sysinfo")
        self.assertEqual((rc, r["hw"]), (0, "mariko"), r)

    def test_files(self):
        src = os.path.join(self.tmp, "a.bin")
        open(src, "wb").write(bytes(range(256)) * 400)
        rc, r = self.sw("put", src, "switch/test/")
        self.assertEqual(rc, 0, r)
        rc, r = self.sw("ls", "switch/test")
        self.assertEqual([e["name"] for e in r["entries"]], ["a.bin"])
        rc, r = self.sw("get", "switch/test/a.bin", os.path.join(self.tmp, "b.bin"))
        self.assertEqual(open(os.path.join(self.tmp, "b.bin"), "rb").read(), open(src, "rb").read())
        rc, r = self.sw("put", src, "atmosphere/x.bin")
        self.assertNotEqual(rc, 0)
        self.assertIn("protected", r["error"])
        rc, r = self.sw("rm", "switch/test/a.bin")
        self.assertEqual(rc, 0, r)

    def test_sync(self):
        src = os.path.join(self.tmp, "game")
        os.makedirs(os.path.join(src, "data"), exist_ok=True)
        for n, d in (("app.nro", b"x" * 300000), ("data/a.pak", b"a" * 1000), ("data/b.pak", b"b" * 1000)):
            open(os.path.join(src, *n.split("/")), "wb").write(d)
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual((rc, len(r["uploaded"]), r["unchanged"]), (0, 3, 0), r)
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual((rc, r["uploaded"], r["unchanged"], r["compare"]), (0, [], 3, "sha256"), r)
        open(os.path.join(src, "data", "b.pak"), "wb").write(b"c" * 1000)   # same size, new content
        rc, r = self.sw("sync", src, "switch/game", "--dry")
        self.assertEqual(r["would_upload"], ["switch/game/data/b.pak"], r)
        rc, r = self.sw("sync", src, "switch/game", "--size-only")
        self.assertEqual((r["uploaded"], r["compare"]), ([], "size"), r)
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual(r["uploaded"], ["switch/game/data/b.pak"], r)
        self.assertEqual(open(os.path.join(self.tmp, "sd", "switch", "game", "data", "b.pak"), "rb").read(), b"c" * 1000)
        open(os.path.join(src, "bad name.bin"), "wb").write(b"1")
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual(rc, swkit.EXIT_USAGE, r)
        os.remove(os.path.join(src, "bad name.bin"))

    def test_put_reports_device_timing(self):
        src = os.path.join(self.tmp, "t.bin")
        open(src, "wb").write(bytes(300000))
        rc, r = self.sw("put", src, "switch/t.bin")
        self.assertEqual((rc, r["device"]["thread"]), (0, 1), r)

    def test_bad_sd_paths_rejected(self):
        src = os.path.join(self.tmp, "t.bin")
        open(src, "wb").write(b"1")
        for argv in (["put", src, "switch/a b.bin"], ["get", "../x", self.tmp], ["rm", "/abs"], ["ls", "a:b"]):
            rc, r = self.sw(*argv)
            self.assertEqual(rc, swkit.EXIT_USAGE, (argv, r))

    def test_bad_fileput_closes_connection(self):
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        s.sendall(b"filePut switch/x.bin 12abc\r\nfileDel switch/x.bin\r\n")
        data = b""
        while True:
            d = s.recv(4096)
            if not d:
                break
            data += d
        s.close()
        self.assertIn(b"connection closed", data)
        self.assertNotIn(b"OK", data)   # the following line was not executed as a command

    def test_failed_reboot_is_json(self):
        rc, r = self.sw("reboot", "--entry", "1")   # mock refuses real reboots -> code != 0, must still be JSON
        self.assertNotEqual(rc, 0)
        self.assertIn("lines", r)

    def test_crashes(self):
        d = os.path.join(self.tmp, "sd", "atmosphere", "crash_reports")
        os.makedirs(d, exist_ok=True)
        for n in ("01700000000_0100000000001000.log", "01800000000_010000000000100d.log"):
            open(os.path.join(d, n), "w").write("crash")
        rc, r = self.sw("crashes", "--fetch", os.path.join(self.tmp, "cr"))
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["reports"][0]["name"], "01800000000_010000000000100d.log")

    def test_install_sysmodule(self):
        nsp = os.path.join(self.tmp, "exefs.nsp")
        open(nsp, "wb").write(b"PFS0" + bytes(5000))
        rc, r = self.sw("install-sysmodule", nsp)
        self.assertEqual(rc, 0, r)
        open(nsp, "wb").write(b"NOPE" + bytes(5000))
        rc, r = self.sw("install-sysmodule", nsp)
        self.assertEqual(rc, swkit.EXIT_USAGE, r)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "sd", "atmosphere", "contents", swkit.SYSBOTBASE_TID, "exefs.nsp")))

    def test_reboot_dry(self):
        rc, r = self.sw("reboot", "--entry", "1", "--dry")
        self.assertEqual(rc, 0, r)
        self.assertTrue(any("dry" in l for l in r["lines"]))

    def test_bench(self):
        rc, r = self.sw("bench", "--reps", "2")
        self.assertEqual(rc, 0, r)
        self.assertIn("grid", r["results"])


class StockTest(KitTest):
    """Same core commands against a stock-like sys-botbase (no extension commands, fence-flushed replies)."""
    stock = True


del KitTest   # only run the concrete subclasses

if __name__ == "__main__":
    unittest.main()
