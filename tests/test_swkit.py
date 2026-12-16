"""Offline tests: swkit against tools/mock_autodev.py.  Run: python -m unittest discover -s tests"""
import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import mock_autodev  # noqa: E402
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


class ClassifierTest(unittest.TestCase):
    """Real 160x90 grids captured on HOS 22.5 (Basic White and Basic Black themes)."""
    EXPECT = {
        "light_start": ("start", None), "dark_start": ("start", None),
        "light_home_tile0": ("home", 0), "light_home_tile1": ("home", 1), "dark_home_tile0": ("home", 0),
        "light_home_bar": ("home", None), "light_home_power": ("home", None),
        "light_settings": ("other", None), "dark_settings": ("other", None), "light_sleep_dialog": ("dialog", None), "dark_sleep_dialog": ("dialog", None), "game_hud_gridmap": ("other", None), "light_hbmenu": ("hbmenu", None),"light_picker": ("picker", None), "dark_picker": ("picker", None),
        "light_lock3": ("lock3", None),   # Screen Lock "Press the same button three times" (Mariko OLED, sysmodule screenGrid)
        "dark_lock3": ("lock3", None),    # same screen in Basic Black (grid decoded from a pixelPeek JPEG)
        "error_dialog": ("error", None),  # "The software was closed because an error occurred." after an app crash
    }

    def test_real_screens(self):
        for name, want in self.EXPECT.items():
            rgb = open(os.path.join(DATA, "screens", name + ".rgb"), "rb").read()
            st = swkit.classify(160, 90, rgb)
            self.assertEqual((st["screen"], st["tile"]), want, name)

    def test_start_never_matches_a_dialog(self):
        # the 0.3.2 sysmodule classified by JPEG size; the Sleep dialog (81 KB) fell into the "start" band
        rgb = open(os.path.join(DATA, "screens", "light_sleep_dialog.rgb"), "rb").read()
        self.assertNotEqual(swkit.classify(160, 90, rgb)["screen"], "start")

    def test_hbmenu(self):
        g = grid((0xE9, 0xEC, 0xF1))
        paint(g, 0, 640, 1280, 720, (0x26, 0x98, 0xBD))
        self.assertEqual(swkit.classify(160, 90, bytes(g))["screen"], "hbmenu")

    def test_hood_cam_blue_body_is_not_hbmenu(self):
        # 2026-12-11 (dev-2): a blue car body under hood / driver cam filled the bottom row (38/41 frames read hbmenu)
        g = grid((0x60, 0x70, 0x80))
        for i, y in enumerate(range(0, 400, 40)):   # sky / scenery: not one uniform colour
            paint(g, 0, y, 1280, y + 40, (0x70 + 9 * i, 0x90 + 6 * i, 0xC0 - 4 * i))
        paint(g, 0, 400, 1280, 560, (0x50, 0x50, 0x48))   # road
        paint(g, 0, 560, 1280, 720, (0x20, 0x40, 0xB0))   # bonnet
        self.assertNotEqual(swkit.classify(160, 90, bytes(g))["screen"], "hbmenu")

    def test_netloader_dialog(self):
        g = grid((0x8E, 0x8F, 0x93))
        paint(g, 250, 210, 1030, 510, (0xE9, 0xEC, 0xF1))
        paint(g, 0, 640, 1280, 720, (0x17, 0x5B, 0x72))
        self.assertEqual(swkit.classify(160, 90, bytes(g))["screen"], "dialog")

    def test_dark(self):
        self.assertEqual(swkit.classify(160, 90, bytes(grid((0, 0, 0))))["screen"], "dark")

    def test_hash(self):
        a = swkit.dhash(160, 90, bytes(grid()))
        g = grid()
        paint(g, 640, 0, 1280, 720, (0, 0, 0))   # light -> dark edge sets dHash bits
        self.assertGreater(swkit.hamming(a, swkit.dhash(160, 90, bytes(g))), 0)
        self.assertEqual(swkit.hamming(a, a), 0)


class FocusMergeTest(unittest.TestCase):
    """0.7.0: console state (focus) decides dialog when available; image classifier only as fallback."""
    T = "01006BD001E06000"

    def m(self, img, state, tid=T):
        f = None if state is None else {"state": state, "app": self.T, "front": ""}
        return swkit.merge_focus({"screen": img, "tile": None}, f, tid)

    def test_hud_false_dialog_overridden(self):   # bright game HUD read as dialog, title in focus
        r = self.m("dialog", "app")
        self.assertEqual((r["screen"], r["dialog_source"], r["image_screen"]), ("other", "state", "dialog"))

    def test_system_screen_over_title_is_dialog(self):
        for s in ("home", "applet", "asleep"):
            r = self.m("other", s)
            self.assertEqual((r["screen"], r["dialog_source"], r["focus"]), ("dialog", "state", s))

    def test_real_dialog_kept(self):
        self.assertEqual(self.m("dialog", "home")["screen"], "dialog")

    def test_other_classes_untouched(self):
        self.assertEqual(self.m("home", "home")["screen"], "home")
        self.assertEqual(self.m("error", "app")["screen"], "error")

    def test_fallbacks_to_image(self):
        # ("asleep", None): stale pre-reboot sleep event with no title (the sysmodule now reports none there)
        for state, tid in ((None, self.T), ("unknown", self.T), ("none", self.T), ("app", None), ("asleep", None)):
            r = self.m("dialog", state, tid)
            self.assertEqual((r["screen"], r["dialog_source"]), ("dialog", "image"))


class KitBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.srv, cls.port = mock_autodev.start_in_thread(sd=os.path.join(cls.tmp, "sd"))
        os.makedirs(os.path.join(cls.tmp, "sd"), exist_ok=True)
        cls.env = {"SWITCH_KIT_STATE": os.path.join(cls.tmp, "state"), "SWITCH_OWNER": "tester"}
        cls.base = ["--host", "127.0.0.1", "--port", str(cls.port)]
        swkit._KIT.clear()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def sw(self, *a, env=None):
        e = dict(self.env)
        e.update(env or {})
        return run(self.base + list(a), e)


class FocusCmdTest(KitBase):
    def test_focus(self):
        old = mock_autodev.State.kit
        try:
            swkit._KIT.clear()
            rc, r = self.sw("focus")
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)   # mock 0.6.9: refused, names the needed version
            mock_autodev.State.kit = "0.7.0"
            swkit._KIT.clear()
            rc, r = self.sw("focus")
            self.assertEqual((rc, r["state"]), (0, "home"), r)
        finally:
            mock_autodev.State.kit = old
            swkit._KIT.clear()


class AudioCmdTest(KitBase):
    def test_audio_silence(self):
        """0.8.5: an all-zero capture is ok=false (digital silence); a sine reports its level."""
        swkit._KIT.clear()
        old = (mock_autodev.State.kit, mock_autodev.State.title)
        mock_autodev.State.kit, mock_autodev.State.title = "0.8.5", "05BE40D400010000"
        try:
            rc, r = self.sw("audio", os.path.join(self.tmp, "s.wav"), "--seconds", "2", "--preroll", "1")
            self.assertEqual(rc, 0, r)
            self.assertEqual(r["bytes"], 2 * 192000)   # 0.8.7: the pre-roll second is recorded but not kept
            self.assertEqual(r["preroll_s"], 1)
            self.assertEqual(r["first_sound_s"], 0.0)
            rc, r = self.sw("audio", os.path.join(self.tmp, "s.wav"), "--seconds", "2", "--preroll", "0")
            self.assertEqual(rc, 0, r)
            self.assertAlmostEqual(r["peak_dbfs"], -12.3, delta=0.5)
            rc, r = self.sw("audio", os.path.join(self.tmp, "a.wav"), "--seconds", "2")   # 0.8.8 default: preroll auto
            self.assertEqual(rc, 0, r)
            self.assertEqual((r["bytes"], r["preroll_s"], r["first_sound_s"]), (2 * 192000, 0.0, 0.0))
            mock_autodev.State.kit = "0.8.9"   # timeline + gap trailer, raw mode
            swkit._KIT.clear()
            rc, r = self.sw("audio", os.path.join(self.tmp, "g.wav"), "--seconds", "2", "--preroll", "0", "--raw")
            self.assertEqual(rc, 0, r)
            self.assertEqual(r["bytes"], 2 * 192000)
            self.assertEqual(r["gaps"], [[1.0, 0.021]])
            self.assertEqual((r["send_max_ms"], r["wifi_bars_min"]), (12, 3))
            self.assertTrue(os.path.exists(r["raw"]) and os.path.exists(r["meta"]))
            mock_autodev.State.kit = "0.8.10"   # abandonable Transfer: counters in END and GRCPROBE (numeric version compare)
            swkit._KIT.clear()
            mock_autodev.State.grcd_gen = 0
            rc, r = self.sw("grcprobe", "audio", "1", "--begin-none")
            self.assertNotEqual(rc, 0, r)   # no packets
            self.assertIn("pkts", r, r)
            self.assertEqual((r["pkts"], r["abandoned"], r["gen"], r["begun"]), (0, 1, 1, "none"))
            rc, r = self.sw("audio", os.path.join(self.tmp, "n.wav"), "--seconds", "1", "--preroll", "0")
            self.assertEqual(rc, 0, r)
            self.assertEqual((r["abandoned"], r["grcd_gen"]), (0, 1))
            mock_autodev.State.kit = "0.8.5"
            swkit._KIT.clear()
            mock_autodev.State.audio_silent = True
            rc, r = self.sw("audio", os.path.join(self.tmp, "z.wav"), "--seconds", "2", "--preroll", "0")
            self.assertNotEqual(rc, 0, r)
            self.assertIn("digital silence", r["error"])
            self.assertEqual(r["zero_s"], 2)
            rc, r = self.sw("audio", os.path.join(self.tmp, "z2.wav"), "--seconds", "2", "--preroll", "auto:1")
            self.assertNotEqual(rc, 0, r)   # silence for the whole wait: nothing kept, still digital silence
            self.assertIn("digital silence", r["error"])
        finally:
            mock_autodev.State.audio_silent = False
            mock_autodev.State.kit, mock_autodev.State.title = old
            swkit._KIT.clear()

    def test_expect_kit(self):
        """0.8.5: info --expect-kit is the per-arm version check."""
        swkit._KIT.clear()
        old = mock_autodev.State.kit
        mock_autodev.State.kit = "0.8.5"
        try:
            rc, r = self.sw("info", "--expect-kit", "0.8.5")
            self.assertEqual(rc, 0, r)
            swkit._KIT.clear()
            rc, r = self.sw("info", "--expect-kit", "0.8.4")
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        finally:
            mock_autodev.State.kit = old
            swkit._KIT.clear()

    def test_busy_retry(self):
        """0.8.5: a kit over its client cap answers "ERR busy"; swkit retries, then gives up with EXIT_BUSY."""
        swkit._KIT.clear()
        mock_autodev.State.busy_left = 2
        try:
            rc, r = self.sw("info", env={"SWKIT_BUSY_WAIT": "10"})
            self.assertEqual(rc, 0, r)
            self.assertEqual(mock_autodev.State.busy_left, 0)
            swkit._KIT.clear()
            mock_autodev.State.busy_left = 100
            rc, r = self.sw("info", env={"SWKIT_BUSY_WAIT": "0.6"})
            self.assertEqual(rc, swkit.EXIT_BUSY, r)
        finally:
            mock_autodev.State.busy_left = 0
            swkit._KIT.clear()

    def test_nacp_field(self):
        """0.8.3: video_capture is 0x3035; 0.8.0-0.8.2 read 0x3034 (screenshot). fwdd2: screenshot=2, video_capture=0."""
        mock_autodev.State.kit, mock_autodev.State.title = "0.8.3", "05BE40D400010000"
        mock_autodev.State.screenshot, mock_autodev.State.video_capture = 2, 0
        try:
            rc, r = self.sw("grcprobe", "video", "1")
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)
            self.assertIn("video capture off", r["error"])
            mock_autodev.State.screenshot, mock_autodev.State.video_capture = 0, 2   # retail: screenshot allowed (0), capture on
            rc, r = self.sw("grcprobe", "video", "1")
            self.assertEqual((rc, r["vc"]), (0, 2), r)
            mock_autodev.State.kit = "0.8.2"
            swkit._KIT.clear()
            rc, r = self.sw("grcprobe", "video", "1")
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)   # swkit 0.8.3 refuses kits that read the wrong byte
        finally:
            mock_autodev.State.screenshot = 0

    def test_grcprobe(self):
        mock_autodev.State.kit, mock_autodev.State.title = "0.8.2", "0100000000010000"
        rc, r = self.sw("grcprobe", "video", "2")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)   # needs 0.8.3
        mock_autodev.State.kit = "0.8.3"
        swkit._KIT.clear()
        rc, r = self.sw("grcprobe", "audio", "2", "--no-begin")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertIn("begin=skip", r["error"])
        rc, r = self.sw("grcprobe", "video", "2")
        self.assertEqual((rc, r["stream"], r["begun"], r["vc"]), (0, "video", "new", 2), r)
        self.assertGreater(r["pkts"], 0)
        rc, r = self.sw("grcprobe", "audio", "1")
        self.assertEqual((rc, r["begun"], r["stuck"]), (0, "proc", 0), r)
        mock_autodev.State.title = ""
        rc, r = self.sw("grcprobe", "audio", "1")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)

    def setUp(self):
        self.old = (mock_autodev.State.kit, mock_autodev.State.title, mock_autodev.State.video_capture)
        swkit._KIT.clear()

    def tearDown(self):
        mock_autodev.State.kit, mock_autodev.State.title, mock_autodev.State.video_capture = self.old
        mock_autodev.State.audio_begun = False
        swkit._KIT.clear()

    def test_refused_on_old_kit(self):
        rc, r = self.sw("audio", os.path.join(self.tmp, "a.wav"), "--seconds", "1")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)

    def test_wav(self):
        mock_autodev.State.kit, mock_autodev.State.title = "0.8.4", "0100000000010000"
        p = os.path.join(self.tmp, "a.wav")
        rc, r = self.sw("audio", p, "--seconds", "1")
        self.assertEqual((rc, r["bytes"], r["s"], r["begun"]), (0, 192000, 1.0, "new"), r)
        import wave
        with wave.open(p) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()), (48000, 2, 2, 48000))
            fr = w.readframes(48)
        self.assertGreater(max(abs(v) for v in struct.unpack("<96h", fr)), 7000)   # the mock's sine, not silence
        rc, r = self.sw("audio", p, "--seconds", "1")
        self.assertEqual((rc, r["begun"]), (0, "boot"), r)   # second call: no new Begin

    def test_refusals(self):
        mock_autodev.State.kit = "0.8.4"
        mock_autodev.State.title = ""
        rc, r = self.sw("audio", os.path.join(self.tmp, "b.wav"), "--seconds", "1")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertIn("no title", r["error"])
        mock_autodev.State.title, mock_autodev.State.video_capture = "0100000000010000", 0
        rc, r = self.sw("audio", os.path.join(self.tmp, "b.wav"), "--seconds", "1")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertIn("video capture off", r["error"])

    def test_no_begin_refused_before_begin(self):
        mock_autodev.State.kit, mock_autodev.State.title = "0.8.4", "0100000000010000"
        rc, r = self.sw("audio", os.path.join(self.tmp, "c.wav"), "--seconds", "1", "--no-begin")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertIn("begin=skip", r["error"])

    def test_refused_on_080(self):   # 0.8.0 never called grcdBegin: its reader blocks
        mock_autodev.State.kit, mock_autodev.State.title = "0.8.0", "0100000000010000"
        rc, r = self.sw("audio", os.path.join(self.tmp, "d.wav"), "--seconds", "1")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)


class ExtLeaseTest(KitBase):
    """0.8.1: reboot-class actions refuse while another tool's lease file names another holder."""
    def lease(self, owner, minutes=30, name="ext.lock", **kw):
        p = os.path.join(self.tmp, name)
        exp = (swkit.datetime.now(swkit.timezone.utc) + swkit.timedelta(minutes=minutes)).isoformat()
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"owner": owner, "expires": exp, "tag": "runner", **kw}, f)
        return p

    def test_reboot_refused(self):
        p = self.lease("runner-a")
        rc, r = self.sw("--lease-file", p, "reboot", "--dry")
        self.assertEqual(rc, swkit.EXIT_BUSY, r)
        self.assertIn("runner-a", r["error"])
        rc, r = self.sw("reboot", "--dry", env={"SWKIT_LEASE_FILE": p})
        self.assertEqual(rc, swkit.EXIT_BUSY, r)

    def test_install_reboot_refused_before_upload(self):
        p = self.lease("runner-a")
        nsp = os.path.join(self.tmp, "x.nsp")
        with open(nsp, "wb") as f:
            f.write(b"PFS0" + bytes(0x1000))
        rc, r = self.sw("--lease-file", p, "install-sysmodule", nsp, "--reboot")
        self.assertEqual(rc, swkit.EXIT_BUSY, r)
        rc, r = self.sw("--lease-file", p, "install-sysmodule", nsp)   # no reboot: not reboot-class
        self.assertNotEqual(rc, swkit.EXIT_BUSY, r)

    def test_allowed_cases(self):
        self.assertEqual(self.sw("--lease-file", self.lease("tester", name="own.lock"), "reboot", "--dry")[0], 0)   # own lease
        self.assertEqual(self.sw("--lease-file", self.lease("runner-a", -5, name="old.lock"), "reboot", "--dry")[0], 0)   # expired
        self.assertEqual(self.sw("--lease-file", os.path.join(self.tmp, "none.lock"), "reboot", "--dry")[0], 0)   # absent
        p = self.lease("runner-a", name="f.lock")
        rc, r = self.sw("--lease-file", p, "--force-lease", "operator asked", "reboot", "--dry")
        self.assertEqual((rc, r["forced_lease"]["reason"]), (0, "operator asked"), r)

    def test_dotnet_and_bad_files(self):
        p = os.path.join(self.tmp, "net.lock")
        exp = (swkit.datetime.now() + swkit.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S.1234567")   # naive local, 7 digits
        with open(p, "w", encoding="utf-8-sig") as f:
            json.dump({"owner": "runner-b", "expires": exp}, f)
        self.assertEqual(self.sw("--lease-file", p, "reboot", "--dry")[0], swkit.EXIT_BUSY)
        with open(p, "w") as f:
            f.write("{garbage")
        self.assertEqual(self.sw("--lease-file", p, "reboot", "--dry")[0], swkit.EXIT_BUSY)   # unreadable = held

    def test_wav_header(self):
        h = swkit.wav_header(192000)
        self.assertEqual((len(h), h[:4], h[8:16], struct.unpack("<I", h[40:44])[0]), (44, b"RIFF", b"WAVEfmt ", 192000))


class KitTest(KitBase):
    def test_info(self):
        rc, r = self.sw("info")
        self.assertEqual(rc, 0, r)
        self.assertTrue(r["kit"])
        self.assertTrue(r["supported"])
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
        self.assertEqual(r["screen"], "dark")   # mock default grid is black
        rc, r = self.sw("wait", "--hash", r["hash"], "--timeout", "3")
        self.assertEqual((rc, r["matched"]), (0, "hash"), r)
        rc, r = self.sw("wait", "--screen", "home", "--timeout", "1")
        self.assertEqual(rc, swkit.EXIT_TIMEOUT, r)

    def test_inputs(self):
        mock_autodev.State.inputs.clear()
        for a in (["press", "B"], ["press", "A", "--with-held", "R", "--hold", "10"], ["press", "ZR", "--times", "3", "--gap", "10"],
                  ["stick", "LEFT", "0", "32767", "--ms", "10"], ["touch", "100", "200"], ["touch", "1", "1", "50", "50"]):
            rc, r = self.sw(*a)
            self.assertEqual(rc, 0, (a, r))
        self.assertIn("press R", mock_autodev.State.inputs)
        self.assertIn("release R", mock_autodev.State.inputs)
        self.assertIn("setStick LEFT 0 0", mock_autodev.State.inputs)
        self.assertEqual(mock_autodev.State.inputs.count("click ZR"), 3)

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

    def test_setup_saves_console(self):
        cj = os.path.join(self.tmp, "consoles_setup.json")
        rc, r = self.sw("setup", "--save", "mybox", env={"SWITCH_CONSOLES": cj})
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["recommended"]["entry"], 0)
        saved = json.load(open(cj))["mybox"]
        self.assertEqual((saved["reboot_entry"], saved["hw"], saved["host"]), (0, "mariko", "127.0.0.1"))

    def test_launch_tile(self):
        rgb = open(os.path.join(DATA, "screens", "light_home_tile1.rgb"), "rb").read()
        mock_autodev.State.grid = (160, 90, rgb)
        mock_autodev.State.inputs = []
        try:
            rc, r = self.sw("launch", "--tile", "0")   # wrong tile selected: refused on the console, nothing pressed
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)
            self.assertIn("tile 0", r["error"])
            self.assertEqual(mock_autodev.State.inputs, [])
            rc, r = self.sw("launch", "--tile", "1")
            self.assertEqual(rc, 0, r)
            self.assertEqual((r["title_id"], r["override"]), ("0100000000010000", True))
            rc, r = self.sw("launch", "--tile", "1")   # an application runs now
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        finally:
            mock_autodev.State.grid, mock_autodev.State.title = None, ""

    def test_launch_title(self):
        rgb = open(os.path.join(DATA, "screens", "light_home_tile1.rgb"), "rb").read()
        mock_autodev.State.grid = (160, 90, rgb)
        mock_autodev.State.inputs = []
        try:
            rc, r = self.sw("launch", "--title", "01000000000F0000")   # not installed: nothing pressed
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)
            self.assertEqual(mock_autodev.State.inputs, [])
            # ns index 1 = tile 1 (already selected, no moves); the mock starts 0100000000010000 -> mismatch reported
            rc, r = self.sw("launch", "--title", "0100000000020000")
            self.assertEqual(rc, swkit.EXIT_ERR, r)
            self.assertIn("not 0100000000020000", r["error"])
        finally:
            mock_autodev.State.grid, mock_autodev.State.title = None, ""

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
        self.assertEqual((rc, r["uploaded"], r["unchanged"], r["trusted_by_manifest"]), (0, [], 3, 3), r)
        open(os.path.join(src, "data", "b.pak"), "wb").write(b"c" * 1000)   # same size, new content
        rc, r = self.sw("sync", src, "switch/game", "--dry")
        self.assertEqual(r["would_upload"], ["switch/game/data/b.pak"], r)
        rc, r = self.sw("sync", src, "switch/game", "--size-only")
        self.assertEqual((r["uploaded"], r["compare"]), ([], "size"), r)
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual(r["uploaded"], ["switch/game/data/b.pak"], r)
        self.assertEqual(open(os.path.join(self.tmp, "sd", "switch", "game", "data", "b.pak"), "rb").read(), b"c" * 1000)
        open(os.path.join(src, "with space.bin"), "wb").write(b"1")   # 0.5.1: spaces travel as %20
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual((rc, r["uploaded"]), (0, ["switch/game/with space.bin"]), r)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "sd", "switch", "game", "with space.bin")))
        rc, r = self.sw("sync", src, "switch/game")   # manifest: nothing hashed on the console
        self.assertEqual((r["uploaded"], r["unchanged"], r["trusted_by_manifest"]), ([], 4, 4), r)
        rc, r = self.sw("sync", src, "switch/game", "--verify")
        self.assertEqual((r["compare"], r["trusted_by_manifest"], r["unchanged"]), ("sha256", 0, 4), r)
        open(os.path.join(self.tmp, "sd", "switch", "game", "stale.bin"), "wb").write(b"old")
        rc, r = self.sw("sync", src, "switch/game")
        self.assertEqual(r["remote_only"], ["switch/game/stale.bin"], r)
        rc, r = self.sw("sync", src, "switch/game", "--delete")
        self.assertEqual(r["deleted"], ["switch/game/stale.bin"], r)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "sd", "switch", "game", "stale.bin")))


    def test_large_get_streams(self):
        src = os.path.join(self.tmp, "big.bin")
        data = os.urandom(1 << 20) * 24   # 24 MiB: the old bytes += buffer was quadratic here
        open(src, "wb").write(data)
        rc, r = self.sw("put", src, "switch/big.bin")
        self.assertEqual(rc, 0, r)
        dest = os.path.join(self.tmp, "big_back.bin")
        rc, r = self.sw("get", "switch/big.bin", dest)
        self.assertEqual(rc, 0, r)
        import hashlib
        self.assertEqual((r["bytes"], r["sha256"]), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual(open(dest, "rb").read(), data)
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_spaces_and_percent_in_paths(self):
        src = os.path.join(self.tmp, "my file.txt")
        open(src, "wb").write(b"hello")
        rc, r = self.sw("put", src, "switch/dir with space/100% done.txt")
        self.assertEqual(rc, 0, r)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "sd", "switch", "dir with space", "100% done.txt")))
        rc, r = self.sw("ls", "switch/dir with space")
        self.assertEqual([e["name"] for e in r["entries"]], ["100% done.txt"], r)
        rc, r = self.sw("get", "switch/dir with space/100% done.txt", os.path.join(self.tmp, "back.txt"))
        self.assertEqual(rc, 0, r)
        self.assertEqual(open(os.path.join(self.tmp, "back.txt"), "rb").read(), b"hello")

    def test_protected_put_refused_before_payload(self):
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        s.sendall(b"filePut atmosphere/x.bin 5\r\n")   # no payload sent: the refusal must not wait for it
        data = b""
        while True:
            d = s.recv(4096)
            if not d:
                break
            data += d
        s.close()
        self.assertIn(b"protected", data)
        self.assertIn(b"connection closed", data)

    def test_get_folder(self):
        d = os.path.join(self.tmp, "sd", "switch", "logs dir")
        os.makedirs(os.path.join(d, "sub"), exist_ok=True)
        open(os.path.join(d, "a.log"), "wb").write(b"A" * 700000)
        open(os.path.join(d, "sub", "b.log"), "wb").write(b"B")
        dest = os.path.join(self.tmp, "pulled")
        rc, r = self.sw("get", "switch/logs dir", dest)
        self.assertEqual(rc, 0, r)
        self.assertEqual(sorted(f["name"] for f in r["files"]), ["a.log", "sub/b.log"])
        self.assertEqual(open(os.path.join(dest, "sub", "b.log"), "rb").read(), b"B")
        self.assertEqual(os.path.getsize(os.path.join(dest, "a.log")), 700000)
        rc, r = self.sw("get", "switch/no such thing", dest)
        self.assertNotEqual(rc, 0)

    def test_tail(self):
        f = os.path.join(self.tmp, "sd", "switch", "app.log")
        open(f, "w").write("".join("line %d\n" % i for i in range(100)))
        rc, r = self.sw("tail", "switch/app.log", "-n", "3")
        self.assertEqual((rc, r["lines"]), (0, ["line 97", "line 98", "line 99"]), r)
        rc, r = self.sw("tail", "switch/app.log", "-n", "2", "--bytes", "20")   # partial first line dropped
        self.assertEqual(r["lines"], ["line 98", "line 99"], r)
        import threading, time
        def grow():
            time.sleep(0.4)
            with open(f, "a", newline="\n") as h:
                h.write("new 1\nnew 2\n")
        th = threading.Thread(target=grow)
        th.start()
        out = os.path.join(self.tmp, "tail.txt")
        buf = io.StringIO()
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = swkit.main(self.base + ["tail", "switch/app.log", "-n", "1", "-f", "--interval", "0.1",
                                             "--duration", "1.2", "--out", out])
        finally:
            os.environ.clear()
            os.environ.update(old)
        th.join()
        lines = buf.getvalue().splitlines()
        self.assertEqual(rc, 0)
        self.assertEqual(lines[0], "line 99")
        self.assertIn("new 2", lines)
        self.assertEqual(json.loads(lines[-1])["followed_bytes"], 12)
        self.assertIn("new 1", open(out).read())

    def test_clip_frames(self):
        out = os.path.join(self.tmp, "c.mp4")
        rc, r = self.sw("clip", out, "--seconds", "0.5", "--frames-only")
        self.assertEqual(rc, 0, r)
        self.assertGreater(r["frames"], 3)
        self.assertTrue(open(os.path.join(r["frames_dir"], "frame_00000.jpg"), "rb").read().startswith(b"\xff\xd8"))
        rc, r = self.sw("clip", out, "--seconds", "0.5", "--fps", "4", "--frames-only")
        self.assertLessEqual(r["frames"], 4, r)

    def test_clip_perf_track(self):
        out = os.path.join(self.tmp, "cp.mp4")
        rc, r = self.sw("clip", out, "--seconds", "1", "--fps", "10", "--perf", "0.3", "--frames-only")
        self.assertEqual(rc, 0, r)
        self.assertGreaterEqual(r["perf"]["samples"], 2, r)
        srt = open(r["perf"]["srt"], encoding="utf-8").read()
        self.assertIn(" --> ", srt)
        self.assertIn("CPU ", srt)
        self.assertTrue(open(r["perf"]["csv"]).readline().startswith("t,"))

    def test_diff(self):
        ref = os.path.join(self.tmp, "ref.png")
        rc, r = self.sw("grid", ref)
        self.assertEqual(rc, 0, r)
        rc, r = self.sw("diff", ref)
        self.assertEqual((rc, r["match"], r["mean_diff"], r["changed_pct"]), (0, True, 0.0, 0.0), r)
        rgb = bytearray(160 * 90 * 3)
        for y in range(45):        # top half white
            rgb[y * 480:(y + 1) * 480] = b"\xff" * 480
        mock_autodev.State.grid = (160, 90, bytes(rgb))
        try:
            heat = os.path.join(self.tmp, "heat.png")
            rc, r = self.sw("diff", ref, "--heatmap", heat, "--fail")
            self.assertEqual(rc, swkit.EXIT_ERR, r)
            self.assertEqual(r["changed_pct"], 50.0, r)
            self.assertEqual(swkit.png_read(open(heat, "rb").read())[:2], (640, 360))
            rc, r = self.sw("diff", ref, "--mask", "0,0,1280,360")   # mask the changed half
            self.assertEqual((rc, r["match"], r["compared_px"]), (0, True, 160 * 45), r)
        finally:
            mock_autodev.State.grid = None

    def test_png_read_resample(self):
        rgb = bytes((x * 3 + y) % 256 for y in range(9) for x in range(16 * 3))
        w, h, back = swkit.png_read(swkit.png_bytes(16, 9, rgb, 2))
        self.assertEqual((w, h), (32, 18))
        self.assertEqual(swkit.resample(w, h, back, 16, 9), rgb)
        # filter types 1-4 (what PIL / browsers write): encode one row per filter by hand
        import zlib as z, struct as st
        w, h, raw, prev = 4, 5, b"", bytes(12)
        img = [bytes((x * 40 + y * 7 + c) % 256 for x in range(4) for c in range(3)) for y in range(5)]
        for y, row in enumerate(img):
            f = y % 5
            enc = bytearray()
            for i in range(12):
                a = row[i - 3] if i >= 3 else 0
                b, c = prev[i], prev[i - 3] if i >= 3 else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pred = [0, a, b, (a + b) // 2, a if pa <= pb and pa <= pc else b if pb <= pc else c][f]
                enc.append((row[i] - pred) & 255)
            raw += bytes([f]) + enc
            prev = row
        ch = lambda t, d: st.pack(">I", len(d)) + t + d + st.pack(">I", z.crc32(t + d) & 0xFFFFFFFF)
        png = (b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", st.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
               + ch(b"IDAT", z.compress(raw)) + ch(b"IEND", b""))
        self.assertEqual(swkit.png_read(png)[2], b"".join(img))

    def test_clip_ring_save(self):
        ring = swkit.ClipRing({"host": "127.0.0.1", "port": self.port}, 20, 0.5)
        import time
        time.sleep(1.0)
        ring.stop()
        self.assertEqual(len(ring.frames), 10)   # bounded: fps * seconds
        r = ring.save(Path(self.tmp) / "ring", Path(self.tmp) / "ring.mp4")
        self.assertEqual(r["frames"], 10)
        self.assertTrue((Path(self.tmp) / "ring" / "frame_00009.jpg").exists())

    def test_sysinfo_wake_rate(self):
        rc, r = self.sw("sysinfo", "--wake-rate", "0.5")
        self.assertEqual(rc, 0, r)
        self.assertIn("wake_hz", r)
        self.assertGreaterEqual(r["wakes_delta"], 0)

    def test_rm_empty_folder(self):
        os.makedirs(os.path.join(self.tmp, "sd", "switch", "gone dir", "inner"), exist_ok=True)
        rc, r = self.sw("rm", "switch/gone dir")
        self.assertNotEqual(rc, 0)
        self.assertIn("not empty", r["error"])
        rc, r = self.sw("rm", "switch/gone dir/inner")
        self.assertEqual((rc, r["dir"]), (0, True), r)
        rc, r = self.sw("rm", "switch/gone dir")
        self.assertEqual(rc, 0, r)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "sd", "switch", "gone dir")))
        rc, r = self.sw("rm", "atmosphere")
        self.assertIn("protected", r["error"])

    def test_sync_delete_guards(self):
        src = os.path.join(self.tmp, "one")
        os.makedirs(src, exist_ok=True)
        open(os.path.join(src, "x.bin"), "wb").write(b"x")
        rc, r = self.sw("sync", src, "switch", "--delete")   # top-level folder
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        d = os.path.join(self.tmp, "sd", "switch", "many")
        os.makedirs(d, exist_ok=True)
        for i in range(30):
            open(os.path.join(d, "f%d" % i), "wb").write(b"1")
        rc, r = self.sw("sync", src, "switch/many", "--delete")   # would wipe 30 of 30
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertEqual(len(os.listdir(d)), 30)

    def test_put_reports_device_timing(self):
        src = os.path.join(self.tmp, "t.bin")
        open(src, "wb").write(bytes(300000))
        rc, r = self.sw("put", src, "switch/t.bin")
        self.assertEqual((rc, r["device"]["thread"]), (0, 1), r)
        self.assertTrue(r["device"]["verified"], r)   # 0.6.3: console-side SHA-256 compared

    def test_file_list_refuses_path_names(self):
        class FakeConn:
            def __init__(self, lines):
                self.lines = list(lines)

            def send(self, _):
                pass

            def line(self, timeout=None):
                return self.lines.pop(0)
        for bad in ("..", "a/b", "..\\x", "C:x"):
            with self.assertRaises(swkit.SwkitError):
                swkit.file_list(FakeConn([f"F 1 {bad}", "END 1"]), "switch")
        self.assertEqual(swkit.file_list(FakeConn(["F 1 ok name.txt", "END 1"]), "switch"), [("F", 1, "ok name.txt")])

    def test_ffmpeg_concat_quote(self):
        q = swkit._ffq(Path(self.tmp) / "it's.jpg")
        self.assertTrue(q.endswith("it'\\''s.jpg'"), q)

    def test_bad_sd_paths_rejected(self):
        src = os.path.join(self.tmp, "t.bin")
        open(src, "wb").write(b"1")
        for argv in (["get", "../x", self.tmp], ["rm", "/abs"], ["ls", "a:b"], ["put", src, "switch/a\tb.bin"]):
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

    def test_wait_needs_condition(self):
        rc, r = self.sw("wait", "--timeout", "1")
        self.assertEqual(rc, swkit.EXIT_USAGE, r)

    def test_read_protected(self):
        d = os.path.join(self.tmp, "sd", "config", "nx-autodev")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "token"), "w").write("secret-token")
        rc, r = self.sw("get", "config/nx-autodev/token", self.tmp)
        self.assertNotEqual(rc, 0)
        self.assertIn("protected", r["error"])
        rc, r = self.sw("get", "config/nx-autodev/token", os.path.join(self.tmp, "tok.txt"), "--force")
        self.assertEqual(rc, 0, r)

    def test_lease_restored_after_command(self):
        rc, r = self.sw("lease", "take", "--tag", "manual", "--minutes", "120")
        self.assertEqual(rc, 0, r)
        try:
            self.assertEqual(r["lease"]["tag"], "manual", r)
            rc, r2 = self.sw("reboot", "--entry", "1", "--dry")
            self.assertEqual(rc, 0, r2)
            rc, cur = self.sw("lease", "show")
            self.assertEqual(cur["lease"]["tag"], "manual", cur)   # the command's short lease did not replace or drop it
        finally:
            self.sw("lease", "release")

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
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "sd", "atmosphere", "contents", swkit.KIT_TID, "exefs.nsp")))

    def test_reboot_dry(self):
        rc, r = self.sw("reboot", "--entry", "1", "--dry")
        self.assertEqual(rc, 0, r)
        self.assertTrue(any("dry" in l for l in r["lines"]))

    def test_bench(self):
        rc, r = self.sw("bench", "--reps", "2")
        self.assertEqual(rc, 0, r)
        self.assertIn("grid", r["results"])


def _info(boot, *entries):
    return swkit.parse_boot_info(["BOOT " + boot] + ["ENTRY " + e for e in entries] + ["END %d" % len(entries)])


class RebootPlanTest(unittest.TestCase):
    def test_plain_reboot_when_autoboot_matches(self):
        p = swkit.plan_reboot(_info("hw=erista mode=sys autoboot=1 autoboot_list=0 reboot_payload=hekate reboot_fn=payload emummc_ini=0",
                                    "list=0 n=1 nand=sys forced=0 stock=0 kips=- name=CFW sysMMC"))
        self.assertEqual(p["recommended"]["entry"], 0)
        self.assertIsNone(p["question"])
        self.assertTrue(p["chain_ok"])

    def test_emunand_user_never_gets_sysnand_entry(self):
        p = swkit.plan_reboot(_info("hw=mariko mode=emu autoboot=1 autoboot_list=0 reboot_payload=none reboot_fn=payload emummc_ini=1",
                                    "list=0 n=1 nand=sys forced=1 stock=0 kips=- name=CFW sysMMC",
                                    "list=0 n=2 nand=emu forced=0 stock=0 kips=- name=CFW emuMMC",
                                    "list=0 n=3 nand=sys forced=0 stock=1 kips=- name=Stock"))
        self.assertEqual((p["recommended"]["entry"], p["recommended"]["list"]), (2, 0))   # autoboot is sysMMC: not usable

    def test_no_kip_needed_and_kip_opt_in(self):
        info = _info("hw=mariko mode=sys autoboot=0 autoboot_list=0 reboot_payload=none reboot_fn=payload emummc_ini=0",
                     "list=0 n=1 nand=sys forced=0 stock=0 kips=- name=CFW",
                     "list=0 n=2 nand=sys forced=0 stock=0 kips=hoc.kip name=CFW OC")
        p = swkit.plan_reboot(info)
        self.assertIsNone(p["recommended"])                     # two candidates, no autoboot: ask the user
        self.assertIn("ask the user", p["question"])
        p = swkit.plan_reboot(info, kipmatch="hoc")
        self.assertEqual(p["recommended"]["entry"], 2)

    def test_erista_broken_chain(self):
        p = swkit.plan_reboot(_info("hw=erista mode=sys autoboot=1 autoboot_list=0 reboot_payload=none reboot_fn=normal emummc_ini=0",
                                    "list=0 n=1 nand=sys forced=0 stock=0 kips=- name=CFW"))
        self.assertFalse(p["chain_ok"])
        self.assertEqual(len(p["warnings"]), 2)

    def test_erista_entry_must_be_autoboot(self):
        p = swkit.plan_reboot(_info("hw=erista mode=sys autoboot=1 autoboot_list=0 reboot_payload=hekate reboot_fn=payload emummc_ini=0",
                                    "list=0 n=1 nand=sys forced=0 stock=0 kips=- name=A", "list=0 n=2 nand=sys forced=0 stock=0 kips=- name=B"),
                              entry=2)
        self.assertIn("autoboot", p["question"])


FAKE_NXLINK = r'''
import os, socket, sys, time
print("Sending app.nro, 1234 bytes", flush=True)
print("starting server", flush=True)
if os.environ.get("FAKE_APP_STDIO", "1") == "1":
    s = socket.create_connection(("127.0.0.1", int(os.environ["SWITCH_NXMUX_PORT"])))
    for i in range(3):
        s.sendall(b"app line %d\n" % i)
        time.sleep(0.05)
    s.close()
else:
    time.sleep(30)   # nxlink -s waiting for an app stdio connection that never comes
print("bind: Only one usage of each socket address", flush=True)
sys.exit(1)
'''


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class MuxTest(unittest.TestCase):
    """PC-wide nxlink stdio mux: routing by console IP, control channel, `swkit run` in mux mode."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.env = {"SWITCH_KIT_STATE": os.path.join(cls.tmp, "state"), "SWITCH_OWNER": "tester",
                   "SWITCH_NXMUX_PORT": str(free_port())}

    def setUp(self):
        self.old = dict(os.environ)
        os.environ.update(self.env)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old)

    @classmethod
    def tearDownClass(cls):
        run(["mux", "stop"], cls.env)

    def wait_closed(self, ip, timeout=5):
        import time
        p = os.path.join(self.env["SWITCH_KIT_STATE"], "nxmux", ip + ".closed")
        t = time.time()
        while time.time() - t < timeout:
            if os.path.exists(p):
                return open(p, encoding="utf-8").read().strip()
            time.sleep(0.05)
        return None

    def test_routing_and_status(self):
        import socket
        ok, info = swkit.ensure_mux()
        self.assertTrue(ok, info)
        self.assertTrue(swkit.ensure_mux()[0])            # second caller (another session) reuses it
        d = swkit.mux_dir()
        logs = {}
        ips = ["127.0.0.1"]
        try:                                             # a second loopback address = a second console
            t = socket.socket()
            t.bind(("127.0.0.2", 0))
            t.close()
            ips.append("127.0.0.2")
        except OSError:
            pass
        for ip in ips:
            logs[ip] = os.path.join(self.tmp, "stdio-%s.log" % ip)
            (d / (ip + ".target")).write_text(logs[ip], encoding="utf-8")
        for ip in ips:
            s = socket.socket()
            s.bind((ip, 0))
            s.connect(("127.0.0.1", swkit.mux_port()))
            s.sendall(("hello from %s\n" % ip).encode())
            s.close()
            self.assertEqual(self.wait_closed(ip), logs[ip])
        for ip in ips:
            self.assertEqual(open(logs[ip], encoding="utf-8").read(), "hello from %s\n" % ip)
        rc, r = run(["mux"], self.env)
        self.assertEqual(rc, 0, r)
        self.assertTrue(r["running"])
        self.assertEqual(r["registered"]["127.0.0.1"], {"log": logs["127.0.0.1"], "closed": True, "lease_s": None})

    def _nxmux(self, d, port, *extra):
        import subprocess
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "tools", "nxmux.py"), "--dir", d, "--port", str(port)]
                             + list(extra), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        import time
        for _ in range(50):
            if swkit.mux_ping(port, 0.3):
                return p
            time.sleep(0.1)
        p.kill()
        self.fail("nxmux did not start")

    def test_auto_stop_lease_and_reason(self):
        import time
        d = os.path.join(self.tmp, "mux_lease")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "10.0.0.7.lease"), "w").write("%.1f" % (time.time() + 2))
        open(os.path.join(d, "10.0.0.7.target"), "w").write("x.log")
        port = free_port()
        p = self._nxmux(d, port, "--auto-stop", "1")
        self.assertIn("auto_stop=1", swkit.mux_ping(port))
        time.sleep(1.5)
        self.assertIsNone(p.poll())                       # lease still live
        out, _ = p.communicate(timeout=10)                # lease ends at 2 s, + 1 s grace
        self.assertIn("auto-stop", out)
        self.assertIn("10.0.0.7 (lease expired", out)
        self.assertIn("expired: 10.0.0.7", open(os.path.join(d, "mux.log"), encoding="utf-8").read())

    def test_auto_stop_legacy_target(self):
        import time
        d = os.path.join(self.tmp, "mux_legacy")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "10.0.0.8.target"), "w").write("x.log")   # old-style client: no lease file
        port = free_port()
        t = time.time()
        p = self._nxmux(d, port, "--auto-stop", "1", "--legacy-ttl", "2")
        out, _ = p.communicate(timeout=10)
        self.assertGreaterEqual(time.time() - t, 2.0)
        self.assertIn("no lease, written", out)

    def test_register_refresh_stay_unregister(self):
        port = free_port()
        env = dict(self.env, SWITCH_NXMUX_PORT=str(port))
        log = os.path.join(self.tmp, "ext", "boot1.log")
        try:
            rc, r = run(["mux", "register", "--ip", "10.0.0.9", "--log", log], env)
            self.assertEqual(rc, 0, r)
            rc, r = run(["mux"], env)
            self.assertEqual((r["running"], r["auto_stop"]), (True, 60.0), r)   # started for a registration: auto-stop
            self.assertGreater(r["registered"]["10.0.0.9"]["lease_s"], 800)
            self.assertTrue(swkit._same_dir(r["mux_dir"], r["dir"]))
            rc, r = run(["mux", "refresh", "--ip", "10.0.0.9", "--ttl", "30"], env)
            self.assertEqual(rc, 0, r)
            rc, r = run(["mux"], env)
            self.assertLessEqual(r["registered"]["10.0.0.9"]["lease_s"], 30)
            rc, r = run(["mux", "start", "--idle-exit", "0"], env)   # stay-up mode from now on
            self.assertEqual(rc, 0, r)
            rc, r = run(["mux"], env)
            self.assertEqual(r["auto_stop"], 0.0, r)
            rc, r = run(["mux", "unregister", "--ip", "10.0.0.9", "--log", log + ".other"], env)
            self.assertFalse(r["unregistered"])               # points elsewhere: left alone
            rc, r = run(["mux", "unregister", "--ip", "10.0.0.9"], env)
            self.assertTrue(r["unregistered"])
            rc, r = run(["mux", "refresh", "--ip", "10.0.0.9"], env)
            self.assertNotEqual(rc, 0)
        finally:
            run(["mux", "stop"], env)

    def test_register_reports_other_state_folder(self):
        port = free_port()
        other = os.path.join(self.tmp, "other_state_mux")
        p = self._nxmux(other, port, "--idle-exit", "0")
        try:
            env = dict(self.env, SWITCH_NXMUX_PORT=str(port))
            rc, r = run(["mux", "register", "--ip", "10.0.0.10", "--log", os.path.join(self.tmp, "b.log")], env)
            self.assertEqual(rc, swkit.EXIT_REFUSED, r)
            self.assertIn("another state folder", r["error"])
            self.assertIn("other_state_mux", r["error"])
            self.assertFalse(os.path.exists(os.path.join(self.env["SWITCH_KIT_STATE"], "nxmux", "10.0.0.10.target")))
        finally:
            p.kill()
            p.communicate()

    def test_run_through_mux(self):
        srv, port = mock_autodev.start_in_thread()
        fake = os.path.join(self.tmp, "fake_nxlink.py")
        open(fake, "w").write(FAKE_NXLINK)
        nro = os.path.join(self.tmp, "app.nro")
        open(nro, "wb").write(b"NRO0")
        saved = swkit.ensure_hbmenu, swkit.classify
        swkit.ensure_hbmenu = lambda *a: {"screen": "hbmenu"}
        swkit.classify = lambda *a, **k: {"screen": "dialog", "tile": None}   # NetLoader dialog after Y
        try:
            rc, r = run(["--host", "127.0.0.1", "--port", str(port), "run", nro, "--timeout", "20", "--clip-always",
                         "--clip-fps", "20", "--out", os.path.join(self.tmp, "run1")], dict(self.env, NXLINK=fake, FFMPEG="none"))
        finally:
            swkit.ensure_hbmenu, swkit.classify = saved
            srv.shutdown()
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["stdio"], "mux")
        self.assertTrue(r["stdio_connected"])
        self.assertEqual(r["log_tail"], ["app line 0", "app line 1", "app line 2"])
        self.assertGreaterEqual(r["clip"]["frames"], 1, r)
        self.assertNotIn("crash_clip", r)
        self.assertFalse(os.path.exists(os.path.join(self.env["SWITCH_KIT_STATE"], "nxmux", "127.0.0.1.target")))

    def test_run_stdio_none_still_uses_s(self):
        srv, port = mock_autodev.start_in_thread()
        fake = os.path.join(self.tmp, "fake_nxlink2.py")
        open(fake, "w").write(FAKE_NXLINK.replace("import os,", "import os, json,").replace(
            'print("Sending', 'open(os.environ["FAKE_ARGS"], "w").write(" ".join(sys.argv[1:]))\nprint("Sending'))
        nro = os.path.join(self.tmp, "app2.nro")
        open(nro, "wb").write(b"NRO0")
        argf = os.path.join(self.tmp, "args.txt")
        saved = swkit.ensure_hbmenu, swkit.classify
        swkit.ensure_hbmenu = lambda *a: {"screen": "hbmenu"}
        swkit.classify = lambda *a, **k: {"screen": "dialog", "tile": None}
        try:
            import time
            t = time.time()
            rc, r = run(["--host", "127.0.0.1", "--port", str(port), "run", nro, "--stdio", "none", "--timeout", "20",
                         "--out", os.path.join(self.tmp, "run2")],
                        dict(self.env, NXLINK=fake, FAKE_APP_STDIO="0", FAKE_ARGS=argf))
            took = time.time() - t
        finally:
            swkit.ensure_hbmenu, swkit.classify = saved
            srv.shutdown()
        self.assertEqual(rc, 0, r)
        self.assertIn("-s", open(argf).read().split())   # upload with -s (no truncated NRO)
        self.assertLess(took, 15)                          # stopped after the upload, not at the 30 s app wait

    def test_kit_caps_detection(self):
        self.assertTrue(swkit.is_kit_caps("rebootTo 1 <entry> <list> [dry] bootInfo uptime=5 kit=0.4.2 auth=0 memory=0"))
        self.assertFalse(swkit.is_kit_caps("rebootTo 1 <entry> <list> [dry] [nounlock] [payload] [rtc] [kipmatch=s] [hw=s] uptime=576"))


CRASH_REPORT = """Atmosphere Crash Report (v1.7):
Result:                          0x367 (2359-0001)
Process Info:
    Process Name:                hbloader
    Program ID:                  01006bd001e06000
Exception Info:
    Type:                        User Break
    Address:                     0000004b57d33104 (myapp + 0x438104)
Crashed Thread Info:
    Registers:
        LR:                      0000004b57d2fcac (myapp + 0x434cac)
        PC:                      0000004b57d33100 (myapp + 0x438100)
    Stack Trace:
        ReturnAddress[00]:       0000004b57d1dfb8 (myapp + 0x422fb8)
        ReturnAddress[01]:       0000007100001000 (nnSdk + 0x1000)
"""

FAKE_ADDR2LINE = r'''
import sys
args = sys.argv[1:]
addrs = [a for a in args if a.startswith("0x")]
for a in addrs:
    print("0x%016x" % int(a, 16))
    print("func_%x" % int(a, 16))
    print("src/main.c:%d" % (int(a, 16) % 1000))
'''


class DevAidsTest(KitBase):
    """0.5.0: telemetry, doctor, wake, macros, crash symbolization, multi-console fan-out (against the mock)."""

    def setUp(self):
        mock_autodev.State.grid, mock_autodev.State.title, mock_autodev.State.inputs = None, "", []
        mock_autodev.State.sleep_handheld = 5

    def test_perf(self):
        rc, r = self.sw("perf", "--every", "0.1", "--duration", "0.35", "--out", os.path.join(self.tmp, "p.csv"))
        self.assertEqual(rc, 0, r)
        self.assertGreaterEqual(r["samples"], 3)
        self.assertEqual(r["cpu_mhz"]["max"], 1020)
        self.assertEqual(r["batt_ma"]["min"], -850)
        head = open(os.path.join(self.tmp, "p.csv")).readline().strip().split(",")
        self.assertEqual(head[:4], ["t", "cpu_mhz", "gpu_mhz", "emc_mhz"])

    def test_doctor(self):
        port = str(free_port())
        env = {"SWITCH_NXMUX_PORT": port}
        try:
            mock_autodev.State.sleep_handheld = 2
            rc, r = self.sw("doctor", env=env)
            by = {c["check"]: c for c in r["checks"]}
            self.assertEqual(by["auto-sleep (handheld)"]["status"], "fail", r)
            self.assertIn("fix", by["auto-sleep (handheld)"])
            self.assertEqual(by["app output path"]["status"], "ok", by["app output path"])   # mock netTest really connects
            self.assertEqual(by["screen lock"]["status"], "info")
            self.assertFalse(r["ok"])
            mock_autodev.State.sleep_handheld = 5
            rc, r = self.sw("doctor", "--no-net", env=env)
            self.assertTrue(r["ok"], [c for c in r["checks"] if c["status"] == "fail"])
        finally:
            run(["mux", "stop"], dict(self.env, **env))

    def test_wake(self):
        mock_autodev.State.grid = (160, 90, open(os.path.join(DATA, "screens", "light_home_tile0.rgb"), "rb").read())
        rc, r = self.sw("wake")
        self.assertEqual((rc, r["home_presses"], r["screen"]), (0, 0, "home"), r)
        mock_autodev.State.grid = (160, 90, bytes(160 * 90 * 3))
        rc, r = self.sw("wake", "--tries", "1")
        self.assertEqual(rc, swkit.EXIT_TIMEOUT, r)
        self.assertIn("click HOME", mock_autodev.State.inputs)

    def test_macro_play(self):
        f = os.path.join(self.tmp, "m.txt")
        open(f, "w").write("# test\npress ZR 30\nwait 0.05\nstick LEFT 100 -200 20\ndown B\nup B\ntouch 10 20\n")
        rc, r = self.sw("macro", "play", f)
        self.assertEqual((rc, r["played"]), (0, 6), r)
        ins = mock_autodev.State.inputs
        for want in ("press ZR", "release ZR", "setStick LEFT 100 -200", "setStick LEFT 0 0", "press B", "release B", "touch 10 20"):
            self.assertIn(want, ins)
        open(f, "w").write("press NOPE\n")
        rc, r = self.sw("macro", "play", f, "--dry")
        self.assertEqual(rc, swkit.EXIT_USAGE, r)

    def test_macro_record(self):
        mock_autodev.State.input_seq = [(0, 0, 0), (1, 0, 0), (1, 0, 0), (1 | 512, 20000, 0), (0, 0, 0), (0, 0, 0, 2)]
        f = os.path.join(self.tmp, "rec.txt")
        rc, r = self.sw("macro", "record", f, "--duration", "0.5", "--hz", "20")
        self.assertEqual(rc, 0, r)
        txt = open(f).read()
        for want in ("down A", "down ZR", "stick LEFT 20480 0", "up A", "up ZR", "stick LEFT 0 0", "press B 50"):   # B: tap between polls
            self.assertIn(want, txt)
        rc, r = self.sw("macro", "play", f)   # a recording plays back
        self.assertEqual(rc, 0, r)

    def test_symbolize(self):
        crash = swkit.parse_crash(CRASH_REPORT)
        self.assertEqual(crash["exception"], "User Break")
        self.assertEqual([f["kind"] for f in crash["frames"]], ["LR", "PC", "ReturnAddress[00]", "ReturnAddress[01]"])
        rep, elf, a2l = (os.path.join(self.tmp, n) for n in ("c.log", "myapp.elf", "a2l.py"))
        open(rep, "w").write(CRASH_REPORT)
        open(elf, "wb").write(b"\x7fELF")
        open(a2l, "w").write(FAKE_ADDR2LINE)
        rc, r = run(["symbolize", rep, "--elf", elf], {"ADDR2LINE": a2l})
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["module"], "myapp")
        self.assertEqual(len(r["backtrace"]), 3)   # nnSdk frame skipped
        self.assertIn("func_438100", r["backtrace"][1])   # PC: exact offset
        self.assertIn("func_434ca8", r["backtrace"][0])   # LR: offset - 4 (call site)

    def test_settings_auto_sleep(self):
        mock_autodev.State.sleep_handheld = 2
        try:
            rc, r = self.sw("settings")
            self.assertEqual((rc, r["auto_sleep"]), (0, "5m"), r)
            rc, r = self.sw("settings", "--auto-sleep", "never")
            self.assertEqual((rc, r["auto_sleep"]), (0, {"old": "5m", "new": "never"}), r)
            self.assertEqual(mock_autodev.State.sleep_handheld, 5)
        finally:
            mock_autodev.State.sleep_handheld = 5

    def test_resources(self):
        rc, r = self.sw("resources")
        self.assertEqual((rc, r["system"]["sessions"]["cur"], r["warnings"]), (0, 500, []), r)
        mock_autodev.State.sessions = 1170
        try:
            rc, r = self.sw("doctor", "--no-net")
            by = {c["check"]: c for c in r["checks"]}
            self.assertEqual(by["kernel resources"]["status"], "warn", by["kernel resources"])
        finally:
            mock_autodev.State.sessions = 500

    def test_fan_out(self):
        cj = os.path.join(self.tmp, "consoles_fan.json")
        json.dump({"a": {"host": "127.0.0.1", "port": self.port}, "b": {"host": "127.0.0.1", "port": self.port}}, open(cj, "w"))
        rc, r = run(["--console", "a,b", "sysinfo"], dict(self.env, SWITCH_CONSOLES=cj))
        self.assertEqual(rc, 0, r)
        self.assertEqual(sorted(r["results"]), ["a", "b"])
        self.assertTrue(all(x["ok"] for x in r["results"].values()))
        self.assertEqual(r["results"]["a"]["console"], "a")

    def test_fan_out_paths_per_console(self):
        args = swkit.build_parser().parse_args(["shot", "out/s.jpg"])
        self.assertEqual(swkit._fan_paths(args)["out/s.jpg"]("oled"), str(swkit.Path("out/s.oled.jpg")))
        args = swkit.build_parser().parse_args(["run", "app.nro", "--out", "runs"])
        self.assertEqual(swkit._fan_paths(args)["runs"]("erista"), str(swkit.Path("runs") / "erista"))


class DoTest(KitBase):
    """0.6.7: step files (`swkit do`) and --brief."""

    def recipe(self, text, name="r.txt"):
        p = os.path.join(self.tmp, name)
        open(p, "w", encoding="utf-8").write(text)
        return p

    def lease_file(self):
        return os.path.join(self.env["SWITCH_KIT_STATE"], "locks", "127.0.0.1.lock")

    def test_full_recipe(self):
        out = os.path.join(self.tmp, "do_out")
        p = self.recipe("# comment\nset who=agent\npress A\nscreen\nexpect screen=dark ok=true\n"
                        "hash\nsave h=hash\nwait --hash ${h} --timeout 2\nkeep matched\nshot ${out}/sub/a.jpg\n"
                        "keep bytes shot_sha=sha256\nsleep 0.05\n")
        rc, r = self.sw("do", p, "--out", out, "--trace")
        self.assertEqual(rc, 0, r)
        self.assertEqual((r["steps"], r["done"]), (11, 11), r)
        self.assertEqual(r["kept"]["bytes"], os.path.getsize(os.path.join(out, "sub", "a.jpg")))
        self.assertEqual(len(r["kept"]["shot_sha"]), 64)
        self.assertEqual(r["kept"]["matched"], "hash")
        self.assertEqual(r["files"], [str(Path(out, "sub", "a.jpg").resolve())])
        self.assertEqual(len(r["trace"]), 11)
        self.assertFalse(os.path.exists(self.lease_file()))   # lease taken for `press`, released afterwards

    def test_fail_runs_on_fail_and_returns_step_code(self):
        p = self.recipe("on-fail shot ${out}/fail.jpg\nscreen\nexpect screen=home\npress A\n")
        out = os.path.join(self.tmp, "do_fail")
        mock_autodev.State.inputs = []
        rc, r = self.sw("do", p, "--out", out)
        self.assertEqual(rc, 5, r)
        self.assertEqual(r["failed"]["line"], 3, r)
        self.assertIn("got dark", r["failed"]["error"])
        self.assertEqual(r["failed"]["on_fail"], ["L1 ok"])
        self.assertTrue(os.path.isfile(os.path.join(out, "fail.jpg")))
        self.assertFalse(any(x.startswith("click") for x in mock_autodev.State.inputs))   # stopped before `press A`

    def test_try_retry_and_vars(self):
        p = self.recipe("try rm nope/none.txt\nexpect ok=false\nretry 1 get ${missing_file} ${out}/x\n")
        rc, r = self.sw("do", p, "--var", "missing_file=nope.bin", "--out", os.path.join(self.tmp, "do_tr"))
        self.assertNotEqual(rc, 0, r)
        self.assertEqual(r["failed"]["line"], 3, r)
        self.assertEqual(r["done"], 2)

    def test_checked_before_anything_runs(self):
        mock_autodev.State.inputs = []
        for body, msg in (("press A\nlease take\n", "not allowed"), ("press A\nwait --screen home --nope 1\n", "unrecognized"),
                          ("press A\nshot ${undefined_var}/a.jpg\n", None), ("press A\ntail log.txt -f\n", "follow"),
                          ("press A\n--host 1.2.3.4 info\n", "global options"), ("press A\nexpect screen\n", "expect FIELD")):
            rc, r = self.sw("do", self.recipe(body, "bad.txt"))
            if msg is None:   # unknown variables are caught when the step runs (save can define them later)
                self.assertEqual(rc, 2, r)
                self.assertIn("unknown variable", r["failed"]["error"])
                continue
            self.assertEqual(rc, 2, (body, r))
            self.assertIn(msg, r["error"])
        self.assertEqual([x for x in mock_autodev.State.inputs if x.startswith("click")], ["click A"])   # only the ${} case ran

    def test_dry(self):
        rc, r = self.sw("do", self.recipe("screen\nhash\n"), "--dry")
        self.assertEqual((rc, r["steps"], r["sends_input"]), (0, 2, False), r)
        rc, r = self.sw("do", self.recipe("press A\n"), "--dry")
        self.assertTrue(r["sends_input"])

    def test_shipped_recipes_check(self):
        rdir = os.path.join(HERE, "..", "recipes")
        names = sorted(n for n in os.listdir(rdir) if n.endswith(".txt"))
        self.assertGreaterEqual(len(names), 4)
        for n in names:
            rc, r = self.sw("do", os.path.join(rdir, n), "--dry")
            self.assertEqual(rc, 0, (n, r))
        rc, r = self.sw("do", os.path.join(rdir, "clip_now.txt"), "--dry")
        self.assertFalse(r["sends_input"])   # documented as lease-free

    def test_lease_of_another_owner(self):
        rc, r = self.sw("lease", "take", "--tag", "other", env={"SWITCH_OWNER": "someone-else"})
        self.assertEqual(rc, 0, r)
        try:
            rc, r = self.sw("do", self.recipe("press A\n"))
            self.assertEqual(rc, 3, r)
            rc, r = self.sw("do", self.recipe("screen\nhash\n"))   # read-only step files need no lease
            self.assertEqual(rc, 0, r)
        finally:
            self.sw("lease", "release", env={"SWITCH_OWNER": "someone-else"})

    def test_brief(self):
        b = swkit.brief({"ok": True, "note": "x", "log_tail": [str(i) for i in range(20)], "points": [[1, 2, 3]] * 4,
                         "s": "y" * 500, "error": "e" * 500, "a": {"b": {"c": {"d": 1}}}})
        self.assertNotIn("note", b)
        self.assertEqual(b["log_tail"], ["... 17 more", "17", "18", "19"])
        self.assertEqual(b["points"], "[4 items]")
        self.assertEqual(len(b["s"]), 160)
        self.assertEqual(len(b["error"]), 400)
        self.assertEqual(b["a"], {"b": "{1 keys}"})
        for i in range(8):
            open(os.path.join(self.tmp, "sd", f"f{i}.txt"), "w").write("x")
        rc, r = self.sw("--brief", "ls", "")
        self.assertEqual(rc, 0, r)
        self.assertIsInstance(r["entries"], str)
        rc, r = self.sw("ls", "", env={"SWITCH_BRIEF": "1"})
        self.assertIsInstance(r["entries"], str)

    def test_led(self):
        rc, r = self.sw("led", "slow")
        self.assertEqual(rc, 0, r)
        self.assertEqual((r["state"], r["set"]), ("slow", 1))
        self.assertEqual(mock_autodev.State.led, "slow")

    def test_screen_settle(self):
        rc, r = self.sw("screen", "--settle", "2")
        self.assertEqual(rc, 0, r)
        self.assertTrue(r["settled"], r)
        self.assertEqual(r["reads"], 2)


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.srv, cls.port = mock_autodev.start_in_thread(sd=os.path.join(cls.tmp, "sd"), token="tok-12345678")
        os.makedirs(os.path.join(cls.tmp, "sd"), exist_ok=True)
        cls.env = {"SWITCH_KIT_STATE": os.path.join(cls.tmp, "state"), "SWITCH_OWNER": "tester"}
        cls.base = ["--host", "127.0.0.1", "--port", str(cls.port)]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        swkit._KIT.clear()

    def test_without_token_is_refused(self):
        rc, r = run(self.base + ["info"], self.env)
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertIn("token", r["error"])

    def test_wrong_token(self):
        rc, r = run(self.base + ["--token", "nope", "info"], self.env)
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)

    def test_with_token(self):
        rc, r = run(self.base + ["--token", "tok-12345678", "sysinfo"], self.env)
        self.assertEqual(rc, 0, r)
        rc, r = run(self.base + ["sysinfo"], dict(self.env, SWITCH_TOKEN="tok-12345678"))
        self.assertEqual(rc, 0, r)

    def test_reboot_authenticates(self):
        # reboot uses its own raw socket; it failed with "ERR auth required" once a token was active
        rc, r = run(self.base + ["--token", "tok-12345678", "reboot", "--entry", "1", "--dry"], self.env)
        self.assertEqual(rc, 0, r)
        rc, r = run(self.base + ["--token", "nope", "reboot", "--entry", "1", "--dry"], self.env)
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)


class UnreachableTest(unittest.TestCase):
    def test_exit_code(self):
        import socket as so
        s = so.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()   # nothing listens there
        rc, r = run(["--host", "127.0.0.1", "--port", str(port), "info"], {"SWITCH_KIT_STATE": tempfile.mkdtemp()})
        self.assertEqual(rc, swkit.EXIT_UNREACHABLE, r)

    def test_silent_console_is_busy_not_stock(self):
        # 0.6.8: a console that accepts but doesn't answer rebootCaps (busy with other clients) was reported as
        # "not the nx-autodev sysmodule (stock sys-botbase ...)"
        import socket as so, threading
        srv = so.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(4); port = srv.getsockname()[1]
        held = []
        threading.Thread(target=lambda: [held.append(srv.accept()) for _ in range(4)], daemon=True).start()
        try:
            rc, r = run(["--host", "127.0.0.1", "--port", str(port), "sysinfo"], {"SWITCH_KIT_STATE": tempfile.mkdtemp()})
        finally:
            srv.close()
        self.assertEqual(rc, swkit.EXIT_BUSY, r)
        self.assertNotIn("stock", r["error"])


class McpTest(KitBase):
    """tools/swkit_mcp.py over stdio against the mock."""

    def test_list_and_call(self):
        import subprocess
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "switch_info", "arguments": {"host": "127.0.0.1"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "switch_shot", "arguments": {"host": "127.0.0.1"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "switch_cli", "arguments":
                 {"host": "127.0.0.1", "argv": ["rm", "atmosphere/x", "--force"]}}}]
        env = dict(os.environ, **self.env, SWITCH_PORT=str(self.port))
        p = subprocess.run([sys.executable, os.path.join(HERE, "..", "tools", "swkit_mcp.py")],
                           input="".join(json.dumps(r) + "\n" for r in reqs), capture_output=True, text=True, env=env, timeout=60)
        out = {r["id"]: r for r in map(json.loads, p.stdout.splitlines())}
        self.assertEqual(sorted(out), [1, 2, 3, 4, 5, 6])
        self.assertEqual(out[1]["result"]["serverInfo"]["name"], "nx-autodev")
        names = [t["name"] for t in out[2]["result"]["tools"]]
        self.assertIn("switch_run", names)
        self.assertIn("switch_do", names)
        info = json.loads(out[3]["result"]["content"][0]["text"])
        self.assertTrue(info["kit"], info)
        self.assertEqual(out[4]["result"]["content"][0]["type"], "image")
        self.assertIn("error", out[5])
        self.assertTrue(out[6]["result"]["isError"])   # 0.6.3: --force through switch_cli needs SWKIT_MCP_ALLOW_FORCE=1
        self.assertIn("refuses --force", out[6]["result"]["content"][0]["text"])


class OldKitTest(KitBase):
    def tearDown(self):
        mock_autodev.State.kit = "0.6.3"
        swkit._KIT.clear()

    def test_old_sysmodule_refused(self):
        mock_autodev.State.kit = "0.6.1"
        swkit._KIT.clear()
        rc, r = self.sw("sysinfo")
        self.assertEqual(rc, swkit.EXIT_REFUSED, r)
        self.assertIn("0.6.3", r["error"])
        rc, r = self.sw("info")   # info still answers and says it is unsupported
        self.assertEqual((rc, r["supported"]), (0, False), r)

if __name__ == "__main__":
    unittest.main()
