import io
import os
import re
import signal
import termios
import types
from unittest.mock import Mock, patch

from nowplaying import app, common, library, pane, player, search, theme
from nowplaying.theme import tint, tint_background

from . import Case, FakeTime, at_once, never, spotify, tid

SONG = {
    "mpris:trackid": "/com/spotify/track/" + tid(2),
    "mpris:length": 200_000_000,
    "mpris:artUrl": "cover",
    "xesam:title": "T" * 300,
    "xesam:artist": ["日本語" * 40],
}


def playing(**more):
    return {"PlaybackStatus": "Playing", "Position": 5_000_000, "Metadata": SONG, "read_at": 1000.0, **more}


class AppTest(Case):
    def setUp(self):
        self.time, self.out = FakeTime(), io.StringIO()
        for module in (library, search, player):
            self.patch(module, background=never)
        for module in (app, player):
            self.patch(module, time=self.time)
        self.patch(app.sys, stdout=self.out)
        for name in ("tab", "tint", "view", "design"):
            self.addCleanup(common.save_text, name, "")
        self.app = app.App()

    def size(self, cols, rows):
        self.patch(app.shutil, get_terminal_size=lambda: (cols, rows))


class Session(AppTest):
    def test_keys_and_clicks_in_any_window(self):
        spotify.save_library()
        spotify.read()
        self.patch(pane, background=at_once)
        self.patch(app.cava, Cava=lambda n, top, stereo: Mock(read=lambda: ([top] * n, [1] * n)))
        for size in ((150, 46), (100, 20), (75, 46), (44, 28), (300, 60), (12, 4), (0, 0)):
            self.size(*size)
            a, seen = app.App(), set()
            a.spectrum, a.cover.able = True, False
            a.lib.local.take()
            a.lib.ctx = spotify.MIX
            a.arrange()
            full = playing(Volume=1.0, Shuffle=True, LoopStatus="Track")
            for name, p in (None, None), ("spotify", full), ("a.b", playing()), ("spotify", playing()):
                a.player.cur = name, p
                for k in ["", *"j2jj\rk\\\\|yv4jlc/ab", "esc", *"3halo\r", "queue", "tab", *"10z=>1on p0r"]:
                    a.on_key("enter" if k == "\r" else k)
                    a.on_mouse(0, 20, 8)
                    if a.dirty or a.listing() != a.listed:
                        a.arrange()
                    if a.cava:
                        a.frame()
                    a.draw()
                    song = a.lay.box[0] - 2 if a.lay.side else max(36, size[0] or 80)  # its right edge
                    new, seen = a.screen.last.items() - seen, seen | a.screen.last.items()
                    for (_, col), text in new:
                        end = col - 1 + app.bare_width(re.sub(r"\x1b\[\d+G", "", text))
                        self.assertLessEqual(end, song if col == 1 else size[0], (size, k, text))
            self.assertFalse(a.quit)


class LayoutTest(AppTest):
    def test_library_grows_without_a_band(self):  # no lyrics, no spectrum: the song needs only its own rows
        for size in ((130, 40), (90, 32), (220, 60), (100, 28)):
            self.size(*size)
            band, none = app.Layout("lyrics", True), app.Layout(None, True)
            _, top, w, h = none.box
            self.assertEqual((none.box[0], w), (3, size[0] - 4))  # underneath, all the width
            self.assertEqual((none.rows, top + h - 1), (none.head + 3, size[1]))  # and down to the bottom
            self.assertGreater(w * h, band.box[2] * band.box[3])
            if none.art:  # the cover ends where the rules do, however wide the window
                self.assertEqual(none.text + 2 + none.art, none.w)
        self.size(150, 24)  # too short for that: beside it, as usual
        self.assertTrue(app.Layout(None, True).side)

    def test_info_fits(self):
        for size in ((150, 46), (100, 20), (75, 46), (40, 10), (220, 60)):
            self.size(*size)
            for band in ("wave", None):
                lay = app.Layout(band, True)
                lines, bars = app.info("a.b.c.d", playing(Volume=1.0, LoopStatus="None"), 5, lay, 3)
                self.assertLessEqual(len(lines), lay.head)
                self.assertIn("time", [what for what, _ in bars.values()])
                for line in lines[1:]:
                    self.assertLessEqual(app.bare_width(line), lay.text)


class KeysTest(Case):
    def keys(self, raw):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        os.write(w, raw.encode())
        os.close(w)
        return list(app.read_keys(r))

    def test_keys(self):
        # shift+enter: kitty's keyboard protocol (also with caps lock on), Konsole; plain enter stays enter
        self.assertEqual(
            self.keys("\x1b[13;2u\x1b[13;66u\x1b[27;2;13~\r"), ["queue", "queue", "queue", "enter"]
        )
        self.assertEqual(self.keys("\x1b[27u\x1b[27;65ua"), ["esc", "esc", "a"])
        self.assertEqual(self.keys("\x1b[1;2A\x1b[97;3u"), [])  # keys nowplaying doesn't use
        self.assertEqual(
            self.keys("\x1b[<0;5;6M\x1b[<0;5;6m\x1b[<65;1;2M"), [("mouse", 0, 5, 6), ("mouse", 65, 1, 2)]
        )
        self.assertEqual(self.keys("\x1b[122;5u\x1b[122;69u"), ["suspend", "suspend"])  # ctrl+z
        for ctrl_c in ("\x1b[99;5u", "\x1b[99;69u"):
            with self.assertRaises(KeyboardInterrupt):
                self.keys(ctrl_c)


class CoverTest(AppTest):  # the colours that follow the cover
    ORANGE_AND_BLUE = theme.hues([[(240, 140, 40)] * 48] * 30 + [[(30, 60, 160)] * 48] * 18)

    def setUp(self):
        super().setUp()
        self.theme, self.base = theme.theme, theme.theme.base
        self.addCleanup(self.theme.show, self.base)
        self.patch(self.theme, from_terminal=True)
        env = patch.dict(os.environ)  # whatever terminal the tests run in
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("KONSOLE_VERSION", None)
        self.app.lay = types.SimpleNamespace(box=None)
        self.found = self.ORANGE_AND_BLUE
        colours = lambda url: self.found if url else []
        self.app.cover = types.SimpleNamespace(colours=colours, clear=lambda: None)

    def follow(self, *waits):
        for secs in (0, *waits):
            self.time.now += secs
            self.app.follow_cover("cover")
        return self.theme.now

    def test_colours_fade(self):
        a, want = self.app, tint(self.base, self.ORANGE_AND_BLUE)
        self.found = None  # it still loads: they stay as they are
        self.assertEqual(self.follow(), self.base)
        self.found = self.ORANGE_AND_BLUE
        half = self.follow(a.FADE / 2)
        self.assertTrue(a.fading)
        self.assertNotIn(half["accent"], (self.base["accent"], want["accent"]))
        self.assertEqual((self.follow(a.FADE / 2), a.fading), (want, False))
        self.assertEqual(self.out.getvalue(), "")  # the background is yours

    def test_c_goes_through_the_ways_to_tint(self):
        def seen(times):
            return [self.app.on_key("c") or common.load_text("tint") for _ in range(times)]

        self.assertEqual(seen(3), ["background", "off", "cover"])
        self.theme.from_terminal = False  # the background could not be put back
        self.assertEqual(seen(3), ["off", "cover", "off"])
        self.assertEqual(self.follow(9), self.base)

    def test_background(self):  # the window's own takes the cover's hue, and is given back
        a, want = self.app, tint_background(self.base, self.ORANGE_AND_BLUE)
        a.tinting = "background"
        self.assertEqual(self.follow(9), want)
        self.assertTrue(self.out.getvalue().endswith(app.SET_BG % want["bg"]))
        self.assertNotIn("\x1b[48;", self.out.getvalue())  # the terminal's setting, not painted cells
        a.on_key("c")
        self.assertEqual(self.follow(9), self.base)
        self.assertTrue(self.out.getvalue().endswith(app.RESET_BG))
        self.assertFalse(a.painted)

    def test_background_in_konsole(self):  # it takes #rrggbb only, and has no way to ask for its own back
        a = self.app
        a.tinting, os.environ["KONSOLE_VERSION"] = "background", "260803"
        self.follow(9)
        self.assertTrue(self.out.getvalue().endswith("\x1b]11;#%02x%02x%02x\x1b\\" % self.theme.now["bg"]))
        a.unpaint()
        self.assertTrue(self.out.getvalue().endswith("\x1b]11;#%02x%02x%02x\x1b\\" % self.base["bg"]))
        self.assertNotIn("rgb:", self.out.getvalue())

    def test_ctrl_z(self):  # the terminal is given back before stopping, and taken again after
        a, seen = self.app, []
        master, slave = os.openpty()
        for fd in (master, slave):
            self.addCleanup(os.close, fd)
        self.addCleanup(signal.signal, signal.SIGTSTP, signal.getsignal(signal.SIGTSTP))
        a.fd, a.old = slave, termios.tcgetattr(slave)
        with patch.object(
            app.os, "kill", lambda _, s: seen.append((s, signal.getsignal(s), self.out.getvalue()))
        ):
            a.suspend()
        ((sig, handler, before),) = seen
        self.assertEqual((sig, handler), (signal.SIGTSTP, signal.SIG_DFL))
        self.assertTrue(before.endswith(app.SCREEN_OFF))
        self.assertTrue(self.out.getvalue().endswith(app.SCREEN_ON))
        self.assertEqual((signal.getsignal(signal.SIGTSTP), a.dirty), (a.suspend, True))


class LineTest(Case):
    def test_line(self):  # for status bars
        for p, track, bar in (
            (
                playing(Metadata={**SONG, "xesam:title": "Song", "xesam:artist": ["Band"]}),
                "Song · Band",
                "0:05 / 3:20",
            ),
            (playing(Metadata={}), "Unknown", "□  "),
            (playing(PlaybackStatus="Stopped"), "", ""),
            (None, "", ""),
        ):
            self.patch(app, pick=lambda: (p and "spotify", p))
            self.assertIn(track, app.ANSI.sub("", app.once("track")))
            self.assertIn(bar, app.ANSI.sub("", app.once("bar")))
