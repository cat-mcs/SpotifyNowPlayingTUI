import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
from collections import deque
from unittest.mock import patch

from nowplaying import app, cava, common, designs, extras, online, theme

from . import HOME, Case, FakeTime


class TextTest(Case):
    def test_text(self):
        self.assertEqual(common.cell("日本語テスト", 5), "日本…")
        self.assertEqual(common.width(common.cell("日本語テスト", 6)), 6)
        self.assertNotIn("\x1b", common.clean("evil\x1b[2Jtitle"))
        self.assertEqual(common.wrap("one two three", 7), ["one two", "three"])
        self.assertEqual(common.wrap("日本語テスト", 4), ["日本", "語テ", "スト"])

    def test_fold(self):
        for name, plain in {
            "A$AP Rocky": "asap rocky",
            "R.E.M.": "rem",
            "Motörhead": "motorhead",
            "Don't": "dont",
            "Mø": "mo",
            "日本": "日本",
        }.items():
            self.assertEqual(common.fold(name), plain)
        self.assertEqual(online.short("Rounds (Special Edition)"), "rounds")
        self.assertEqual(online.short("( )"), online.norm("( )"))

    def test_saves_from_many_threads(self):  # one of them wins: never a mix of two
        for _ in range(20):
            texts = [json.dumps(list(range(k, k + 20000))) for k in range(6)]
            threads = [threading.Thread(target=common.save_text, args=("race", t)) for t in texts]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertIn(common.load_text("race"), texts)
        self.assertEqual([f for f in os.listdir(common.CACHE_DIR) if f.endswith(".tmp")], [])


VGA = dict(enumerate(map(theme.rgb, "000000 aa0000 00aa00 aa5500 0000aa aa00aa 00aaaa aaaaaa".split())))
CATPPUCCIN = [theme.catppuccin(name) for name in theme.CATPPUCCIN]
BLACK, SOLARIZED, WHITE = (
    theme.derive(bg, text, VGA)
    for bg, text in (
        ((0, 0, 0), (170, 170, 170)),
        ((253, 246, 227), (101, 123, 131)),
        ((255, 255, 255), (0, 0, 0)),
    )
)
ORANGE_AND_BLUE = theme.hues([[(240, 140, 40)] * 48] * 30 + [[(30, 60, 160)] * 48] * 18)


class ThemeTest(Case):
    def test_answers(self):
        reply = b"\x1b]4;5;rgb:d3/36/82\x07\x1b]10;rgb:8383/9494/9696\x1b\\\x1b]11;rgb:0000/2b2b/3636\x07\x1b[?62;4c"
        self.assertEqual(theme.parse(reply), ((0, 43, 54), (131, 148, 150), {5: (211, 54, 130)}))

    def test_derive(self):
        for c in CATPPUCCIN:
            self.assertEqual(theme.derive(c["bg"], c["text"], {}), c)
        for c in (BLACK, SOLARIZED, WHITE, theme.derive((0, 43, 54), (131, 148, 150), {})):
            for name in ("accent", "second", "good", "warn", "dim"):
                self.assertGreaterEqual(theme.contrast(c[name], c["bg"]), 2.5, name)
            self.assertGreater(theme.contrast(c["text"], c["sel"]), 3)

    def test_bright_shades(self):  # used where they are easier to read, unless they are another colour
        def blue(bg, text, normal, bright):
            shades = [(i + n, theme.rgb(c)) for n, c in ((0, normal), (8, bright)) for i in range(1, 7)]
            return theme.derive(theme.rgb(bg), theme.rgb(text), dict(shades))["second"]

        self.assertEqual(blue("282828", "ebdbb2", "458588", "83a598"), theme.rgb("83a598"))
        self.assertEqual(blue("fdf6e3", "657b83", "268bd2", "586e75"), theme.rgb("268bd2"))

    def test_hues(self):  # the main vivid colours of a cover; none from a black-and-white one
        (_, _, first), (_, _, second) = ORANGE_AND_BLUE
        self.assertTrue(40 < first < 75 and 230 < second < 290, (first, second))
        self.assertEqual(theme.hues([[(v, v, v) for v in range(0, 240, 5)]] * 48), [])

    def test_tint(self):  # the cover's hue, the theme's lightness, and readable
        hue = ORANGE_AND_BLUE[0][2]
        for base in (*CATPPUCCIN, BLACK, SOLARIZED):
            text = theme.tint(base, ORANGE_AND_BLUE)
            for name in ("bg", "text", "good", "warn", "dim", "off"):
                self.assertEqual(text[name], base[name])
            both = theme.tint_background(base, ORANGE_AND_BLUE)
            self.assertAlmostEqual(theme.lch(both["bg"])[0], theme.lch(base["bg"])[0], delta=0.01)
            if base is not BLACK:  # which has no hue to take
                self.assertLess(abs(theme.lch(both["bg"])[2] - hue), 20)
            for c in (text, both):
                self.assertGreater(theme.contrast(c["text"], c["sel"]), 3)
                self.assertGreaterEqual(
                    min(theme.contrast(c[name], c["bg"]) for name in ("accent", "second")), 3
                )
            if base in CATPPUCCIN:
                accent, before = theme.lch(text["accent"]), theme.lch(base["accent"])
                self.assertAlmostEqual(accent[0], before[0], delta=0.03)
                self.assertLess(abs(accent[2] - hue), 15)
            self.assertIs(theme.tint(base, []), base)  # black and white: the theme as it is
            self.assertIs(theme.tint_background(base, []), base)

    def test_konsole_scheme(self):
        home = tempfile.mkdtemp(dir=HOME)
        colours = {
            "Background": "1,2,3",
            "Color5": "9,8,7",
            "Color5Intense": "6,6,6",
            "Foreground": "200,200,200",
        }
        os.makedirs(home + "/konsole")
        with open(home + "/konsole/My.colorscheme", "w") as f:
            f.write("".join(f"[{name}]\nBold=false\nColor={c}\n\n" for name, c in colours.items()))
        with patch.dict(os.environ, XDG_DATA_HOME=home, XDG_DATA_DIRS="/nowhere"):
            self.assertEqual(theme.konsole_scheme((1, 2, 3), (200, 200, 200)), {5: (9, 8, 7), 13: (6, 6, 6)})
            self.assertEqual(theme.konsole_scheme((1, 2, 4), (200, 200, 200)), {})

    def test_designs(self):
        for draw in designs.DESIGNS.values():
            for chars, half in ((90, 12), (21, 1)):
                bars = [
                    1 + n % (2 * half)
                    for n in range(2 * chars if draw is designs.stereo else (chars + 1) // 2)
                ]
                lines = draw(bars, bars, half, chars, [bars] * 3)
                self.assertEqual([app.bare_width(line) for line in lines], [chars] * 2 * half)


class PictureTest(Case):
    ROWS = [[(255, 0, 0), (0, 255, 0), (0, 0, 255)], [(1, 2, 3), (4, 5, 6), (7, 8, 9)]]

    def bmp(self, bits, top_down=False):  # each row padded to 4 bytes, the bottom one first as a rule
        body = b""
        for row in self.ROWS if top_down else self.ROWS[::-1]:
            line = b"".join(bytes((b, g, r)) + b"\xff" * (bits // 8 - 3) for r, g, b in row)
            body += line + b"\0" * (-len(line) % 4)
        head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
        return (
            head
            + struct.pack("<IiiHHIIiiII", 40, 3, -2 if top_down else 2, 1, bits, 0, len(body), *[0] * 4)
            + body
        )

    def test_pixels(self):
        for bits in (24, 32):
            for top_down in (False, True):
                self.assertEqual(extras.pixels(self.bmp(bits, top_down)), self.ROWS)

    def convert(self):
        png = extras.convert(self.bmp(24), "png")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(extras.pixels(extras.convert(png, "bmp")), self.ROWS)
        bigger = extras.pixels(extras.convert(png, "bmp", (9, 4)))
        self.assertEqual((len(bigger), len(bigger[0])), (4, 9))

    @unittest.skipUnless(extras.PIL, "needs Pillow")
    def test_pillow(self):
        self.convert()

    @unittest.skipUnless(common.MAC, "macOS only")
    def test_sips(self):
        self.patch(extras, PIL=None)
        self.convert()

    @unittest.skipUnless(extras.reader(), "needs Pillow or macOS")
    def test_cover(self):
        self.patch(extras, fetch=lambda url: self.bmp(24), cell_size=lambda: (10, 20))
        cover = extras.load("https://…")
        self.assertEqual(cover[1:3], (3, 2))
        lines = extras.render(cover, 12, 5, False)  # as wide as it goes, and centred
        self.assertEqual(([app.bare_width(line) for line in lines], lines[4].strip()), ([12] * 5, ""))
        self.assertEqual(extras.render(cover, 12, 5, True)[:2], (12, 4))


class LyricsTest(Case):
    def test_parse(self):
        self.assertEqual(extras.parse(dict(syncedLyrics="[00:02.00] b\n[00:01.00] a")), ((1, 2), ("a", "b")))
        self.assertEqual(extras.parse(dict(plainLyrics="a\nb")), (None, ["a", "b"]))
        self.assertIsNone(extras.parse({}))

    def test_look_up(self):  # lrclib answers 400 to 'get' without a length: search instead
        asked = []

        def fetch(url, agent, **query):
            asked.append(url.rsplit("/")[-1])
            if asked[-1] == "get":
                raise urllib.error.HTTPError(url, 404 if query["duration"] == 200 else 400, "", {}, None)
            return json.dumps([dict(duration=200, syncedLyrics="[00:01.00] hi"), dict(duration=9)]).encode()

        self.patch(extras, fetch=fetch)
        for secs in (0, 200):
            self.assertEqual(extras.look_up("Song", "Band", "LP", secs), ((1,), ("hi",)))
        self.assertEqual(asked, ["search", "get", "search"])
        lyrics = extras.Lyrics()
        lyrics.load(("Song", "Band", "LP", 100))  # refused: there are none, rather than 'could not reach'
        self.assertEqual(list(lyrics.store.values()), ["No lyrics for this track"])
        self.assertEqual(lyrics.again, {})

    def test_draw(self):
        lyrics, song = extras.Lyrics(), ("Song", "Band", "LP", 200)
        lyrics.song, lyrics.store[song] = song, ((1, 5), ("one two three", "four"))
        lines = [app.ANSI.sub("", line) for line in lyrics.draw(8, 4, 2)]
        self.assertEqual(lines, [" " * 8, " " * 8, "one two ", "three   "])
        self.assertIn(theme.theme.accent, lyrics.draw(8, 4, 2)[2])  # the line that is sung, in the middle


@unittest.skipIf(common.MAC, "there is no spectrum on macOS")
class CavaTest(Case):
    def start(self, script, stereo=False):  # which runs in place of cava. Its settings are in "$2"
        folder = tempfile.mkdtemp(dir=HOME)
        with open(folder + "/cava", "w") as f:
            f.write("#!/bin/sh\n" + script)
        os.chmod(folder + "/cava", 0o755)
        path = patch.dict(os.environ, PATH=folder + ":" + os.environ["PATH"])
        path.start()
        self.addCleanup(path.stop)
        self.patch(cava, time=FakeTime())
        self.patch(cava.Cava, methods=deque(["pipewire", "pulse"]))
        c = cava.Cava(2, 8, stereo)
        self.addCleanup(c.stop)
        return c

    def again(self, c):
        self.assertIsNone(c.proc)
        cava.time.now += 1
        c.check()
        return c.read()

    def test_comes_back(self):
        c = self.start('echo "1;2"; [ -e "$0.2" ] && exec sleep 9; touch "$0.2"')
        self.assertEqual(c.read(), ([1, 2], [1, 2]))
        self.assertIsNone(c.read())
        self.assertEqual((self.again(c), c.methods[0]), (([1, 2], [1, 2]), "pipewire"))
        cava.time.now += c.QUIET + 1  # it hangs
        c.check()
        self.assertIsNone(c.proc)

    def test_other_sound_system(self):
        c = self.start('grep -q "method = pulse" "$2" || exit 1; echo "3;4"; exec sleep 9')
        self.assertIsNone(c.read())
        self.assertEqual((self.again(c), c.methods[0]), (([3, 4], [3, 4]), "pulse"))

    def test_stereo(self):
        c = self.start('grep -q "bars = 4" "$2" && echo "1;2;3;4"; exec sleep 9', stereo=True)
        self.assertEqual(c.read(), ([2, 1], [3, 4]))

    def test_fewer_bars_than_asked_for(self):  # there is a limit to what cava sends
        self.assertEqual(self.start('echo "5;6"; exec sleep 9', stereo=True).read(), ([5, 5], [6, 6]))
