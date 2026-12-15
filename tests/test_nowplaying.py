# Tests for nowplaying: python3 -m unittest
# A fake player stands in for Spotify, so running them never touches the music; nothing is fetched from the web.
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

os.environ["XDG_CACHE_HOME"] = tempfile.mkdtemp(prefix="nowplaying-test-")
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from nowplaying import (
    app,
    cava,
    common,
    designs,
    extras,
    library,
    mac,
    online,
    player,
    search,
    spotify_db,
    theme,
)


def tid(n):
    return str(n).rjust(22, "0")


CTX = "spotify:playlist:" + tid(99)


class FakeSpotify:
    """Songs 1-9 in a playlist. As the real one: the first OpenUri for a song in a list is ignored, a missing song
    makes it start the next one, and some songs are reported under the id of another copy."""

    def __init__(self, missing=(), copies=None):
        self.missing, self.copies, self.opened, self.log = set(missing), copies or {}, 0, []
        self.p = {
            "PlaybackStatus": "Playing",
            "Shuffle": False,
            "LoopStatus": "None",
            "Volume": 1.0,
            "Position": 5_000_000,
        }
        self.song = tid(50)

    def call(self, svc, iface, method, sig=None, *args, path=None):
        if method == "ListNames":
            return (["org.mpris.MediaPlayer2.spotify"],)
        if method == "GetAll":
            return (
                {
                    **self.p,
                    "Metadata": {
                        "mpris:trackid": "/com/spotify/track/" + self.song,
                        "mpris:length": 200_000_000,
                    },
                },
            )
        self.log.append((method, *args))
        if method == "Set":
            self.p[args[1]] = args[2].unpack()
        if method == "OpenUri":
            self.opened += 1
            uri = args[0]
            if "?context=" in uri and self.opened == 1:
                return ()
            n = int(uri.split("?")[0][-22:])
            while tid(n) in self.missing:
                n += 1
            self.song = self.copies.get(tid(n), tid(n))
        return ()

    def count(self, method):
        return sum(l[0] == method for l in self.log)


class Playing(unittest.TestCase):
    def setUp(self):
        self.real = player.call

    def tearDown(self):
        player.call = self.real

    def make(self, **kw):
        fake = FakeSpotify(**kw)
        player.call = fake.call
        pl = player.Player()
        pl.cur = player.pick()
        return fake, pl

    def open(self, pl, song, following=False):
        pl.request += 1
        pl.open(pl.cur[0], pl.request, song, CTX, following)

    def test_song_in_playlist(self):
        fake, pl = self.make()
        self.open(pl, tid(3))
        self.assertEqual(fake.song, tid(3))
        self.assertEqual(fake.count("OpenUri"), 2)

    def test_substituted_copy_counts_as_the_song(self):
        fake, pl = self.make(copies={tid(3): tid(33)})
        pl.same = lambda t: {t, fake.copies.get(t, t)}
        self.open(pl, tid(3))
        self.assertEqual(fake.song, tid(33))
        self.assertEqual(fake.count("OpenUri"), 2)
        self.open(pl, tid(3))
        self.assertEqual(fake.log[-1], ("SetPosition", "/com/spotify/track/" + tid(33), 0))

    def test_missing_song_is_not_sent_again(self):
        fake, pl = self.make(missing=[tid(3)])
        said = []
        pl.playable = lambda t: t not in fake.missing
        pl.refused = said.append
        self.open(pl, tid(3))
        self.assertEqual(said, [tid(3)])
        self.assertEqual(fake.count("OpenUri"), 2)

    def test_missing_song_nobody_knows_about(self):
        fake, pl = self.make(missing=[tid(3)])
        self.open(pl, tid(3))
        self.assertLessEqual(fake.count("OpenUri"), 3)

    def test_newer_pick_wins(self):
        fake, pl = self.make()
        pl.request = 5
        pl.open(pl.cur[0], 4, tid(3), CTX, False)
        self.assertEqual(fake.count("OpenUri"), 0)

    def test_repeat_song_survives_a_skip(self):
        fake, pl = self.make()
        fake.p["LoopStatus"] = "Track"
        pl.keep_repeat(*player.pick())
        fake.song = tid(51)
        pl.keep_repeat(*player.pick())  # the new song is seen first, the drop after it
        fake.p["LoopStatus"] = "Playlist"
        pl.keep_repeat(*player.pick())
        self.assertEqual(fake.p["LoopStatus"], "Track")

    def test_repeat_switched_off_in_spotify(self):
        fake, pl = self.make()
        fake.p["LoopStatus"] = "Track"
        pl.keep_repeat(*player.pick())
        pl.song_at -= 10
        fake.p["LoopStatus"] = "None"
        pl.keep_repeat(*player.pick())
        self.assertEqual(fake.p["LoopStatus"], "None")

    def test_clock(self):
        c = player.Clock()
        t = time.monotonic()
        p = dict(PlaybackStatus="Playing", Position=10_000_000, read_at=t - 2)
        self.assertAlmostEqual(c.read(p, "a"), 12, 1)
        self.assertAlmostEqual(c.read({**p, "Position": 0, "read_at": t}, "a"), 12, 1)  # a wrong 0 is ignored
        self.assertAlmostEqual(c.read({**p, "Position": 0, "read_at": t + 0.001}, "b"), 0, 1)
        self.assertEqual(c.read(dict(PlaybackStatus="Paused", Position=7_000_000, read_at=t - 9), "b"), 7)


class PaneTest(unittest.TestCase):
    def setUp(self):
        run, library.Library.run = library.Library.run, lambda self: None
        refresh, search.Local.refresh = search.Local.refresh, lambda self, every=0: None
        self.addCleanup(common.save_text, "closed.json", "[]")
        self.addCleanup(setattr, library.Library, "run", run)
        self.addCleanup(setattr, search.Local, "refresh", refresh)
        ids = [tid(n) for n in range(1, 10)]
        rows = [
            dict(kind="playlist", name="Mix", depth=0, uri=CTX, ids=ids),
            dict(kind="folder", name="years", depth=0),
            dict(kind="playlist", name="2024", depth=1, uri="y24", ids=ids[:2]),
            dict(kind="folder", name="old", depth=1),
            dict(kind="playlist", name="1999", depth=2, uri="y99", ids=ids[:1]),
            dict(kind="playlist", name="Last", depth=0, uri="last", ids=[]),
        ]

        def track(title, who, album="LP", copy="", heat=0, first=None):
            first = first or who
            return [
                title,
                who,
                1000,
                tid("al" + common.norm(album)),
                album,
                "",
                first,
                tid(common.norm(first)),
                copy,
                heat,
                spotify_db.words(title, who, album),
                {},
            ]

        tracks = {
            i: track("Song %d" % n, "Band", copy={1: "none", 3: "none", 4: tid(44)}.get(n, ""))
            for n, i in enumerate(ids, 1)
        }
        for n, t in enumerate(
            (
                track("Halo", "Beyoncé", "I Am", heat=80),
                track("Hoppípolla", "Sigur Rós", "Takk...", heat=60),
                track("99 Problems", "JAŸ-Z", "Black", heat=70),
                track("Haze Jay", "Massive Attack, Sarah Jay"),
                track("Lost One", "JAŸ-Z", "Gone", copy="none"),
                track("Creep", "Radiohead", "Pablo", heat=90),
                track("Don't", "Someone, JAŸ-Z", first="Someone"),
            ),
            200,
        ):
            tracks[tid(n)] = t
        common.save_text(
            "library.jsonl",
            spotify_db.json.dumps(dict(tag="x", rows=rows)) + "\n" + spotify_db.json.dumps(tracks) + "\n",
        )
        self.sent = []
        self.pane = library.Pane(lambda *a: self.sent.append(a))
        self.pane.local.take()
        self.draw()
        self.pane.show("open", CTX)
        self.draw()

    def draw(self):
        return self.pane.draw(100, 14, app.colours(), True)

    def test_missing_song_is_marked_and_refused(self):
        self.assertIn("n/a", self.draw()[4])
        self.assertNotIn("n/a", self.draw()[3])
        self.pane.sel = 2
        self.pane.key("enter")
        self.assertEqual(self.sent, [])
        self.assertIn("not available", self.draw()[-1])
        self.pane.sel = 1
        self.pane.key("enter")
        self.assertEqual(self.sent[0][0], tid(2))

    def test_whole_list_starts_at_a_playable_song(self):
        self.pane.key("o")
        self.assertEqual(self.sent[0][3], tid(2))

    def tick(self, n, left):
        self.pane.queue.tick(tid(n), left, False, "None", True)

    def test_queue(self):
        pane, q = self.pane, self.pane.queue
        pane.lib.ctx = CTX
        self.tick(5, 100)
        for n in (8, 9, 1):
            pane.sel = n - 1
            pane.key("queue")  # 1 is missing
        self.assertEqual([e["tid"] for e in q.items], [tid(8), tid(9)])
        self.assertIn("next 1", self.draw()[9])
        self.tick(5, 20)
        self.assertEqual(self.sent, [])
        self.tick(5, 0.8)
        self.assertEqual(self.sent.pop()[:2], (tid(8), CTX))
        self.tick(5, 0.5)
        self.assertEqual(self.sent, [])  # once only
        q.moved -= 9
        self.tick(8, 100)
        self.assertTrue(q.skip())
        self.assertEqual(self.sent.pop()[0], tid(9))
        q.moved -= 9
        self.tick(9, 100)
        self.tick(9, 0.1)
        self.assertEqual(self.sent.pop()[:2], (tid(6), CTX))  # back to the playlist
        q.moved -= 9
        self.tick(6, 100)
        self.tick(6, 0.1)
        self.assertEqual(self.sent, [])
        self.assertFalse(q.skip())

    def test_next_twice_in_a_hurry(self):
        q = self.pane.queue
        self.pane.lib.ctx = CTX
        self.tick(5, 100)
        self.pane.sel = 7
        self.pane.key("queue")
        self.assertTrue(q.skip())
        self.pane.lib.ctx = "elsewhere"
        self.assertTrue(q.skip())
        self.assertEqual(self.sent[-1][:2], (tid(6), CTX))

    def test_queue_with_crossfade(self):
        self.pane.lib.ctx = CTX
        self.tick(5, 8)
        self.pane.sel = 7
        self.pane.key("queue")
        self.tick(6, 200)
        self.assertEqual(self.sent.pop()[0], tid(8))
        self.pane.queue.moved -= 9
        self.tick(8, 0.1)
        self.assertEqual(self.sent.pop()[0], tid(6))

    def test_queue_screen(self):
        pane = self.pane
        pane.sel = 7
        pane.key("queue")
        pane.key("queue")
        self.assertEqual(pane.queue.items, [])
        pane.key("queue")
        pane.show("queue")
        pane.point()
        out = self.draw()
        self.assertIn("Queue  1", out[3])
        self.assertIn("Song 8", out[2])
        pane.key("enter")
        self.assertEqual(self.sent.pop()[0], tid(8))
        self.draw()
        self.assertEqual(pane.mode, "now")

    def found(self, q):
        return [self.pane.local.names[i][0] for i in self.pane.local.search(q)["songs"]]

    def test_search(self):
        self.assertEqual(self.found("beyonce"), ["Halo"])
        self.assertEqual(self.found("sigur ros"), ["Hoppípolla"])
        self.assertEqual(self.found("jay z")[0], "99 Problems")
        self.assertEqual(self.found("jayz")[0], "99 Problems")
        self.assertEqual(self.found("dont"), ["Don't"])
        self.assertEqual(self.found("halo beyonce"), ["Halo"])
        self.assertNotIn("Lost One", self.found("jay-z"))  # not available
        got = self.pane.local.search("radiohed")
        self.assertEqual((got["fixed"], got["artists"][0]["name"]), ("radiohead", "Radiohead"))
        self.assertEqual([a["name"] for a in self.pane.local.search("takk")["albums"]], ["Takk..."])
        self.assertEqual(self.found("zzzz"), [])

    def names(self):
        return [e["name"] for e in self.pane.side()]

    def test_folders(self):
        pane = self.pane
        pane.focus = "side"
        self.assertEqual(self.names()[2:], ["Mix", "years", "2024", "old", "1999", "Last"])
        pane.ssel = 6
        pane.key("h")
        self.assertEqual(pane.side()[pane.ssel]["name"], "old")  # up to its folder
        pane.key("h")
        self.assertEqual(self.names()[2:], ["Mix", "years", "2024", "old", "Last"])
        pane.key("h")
        pane.key("h")
        self.assertEqual(self.names()[2:], ["Mix", "years", "Last"])
        self.assertIn("▸ years", app.ANSI.sub("", "".join(self.draw())))
        pane.local.version += 1
        self.assertEqual(pane.side()[pane.ssel]["name"], "years")  # a refresh does not move the selection
        self.assertEqual(library.json.loads(common.load_text("closed.json")), ["years", "years/old"])
        pane.key("enter")
        self.assertEqual(self.names()[2:], ["Mix", "years", "2024", "old", "Last"])
        pane.ssel += 2
        pane.key("l")
        self.assertIn("1999", self.names())

    def test_copy_is_found_in_the_list(self):
        self.pane.lib.ctx = CTX
        self.pane.cur = tid(44)
        self.assertEqual(self.pane.playing_row(self.pane.view()), 3)

    def test_lines_fill_their_width(self):
        for l in self.draw():
            self.assertLessEqual(common.width(re.sub(r"\x1b\[[0-9;]*[mG]", "", l)), 100)


class Parts(unittest.TestCase):
    def test_text(self):
        self.assertEqual(common.cell("日本語テスト", 5), "日本…")
        self.assertEqual(common.width(common.cell("日本語テスト", 6)), 6)
        self.assertNotIn("\x1b", common.clean("evil\x1b[2Jtitle"))
        self.assertEqual(common.wrap("one two three", 7), ["one two", "three"])
        self.assertEqual(common.wrap("日本語テスト", 4), ["日本", "語テ", "スト"])

    def test_keys(self):
        def keys(raw):
            r, w = os.pipe()
            os.write(w, raw.encode())
            os.close(w)
            try:
                return list(app.read_keys(r))
            finally:
                os.close(r)

        # shift+enter: kitty's keyboard protocol (also with caps lock on), Konsole; plain enter stays enter
        self.assertEqual(keys("\x1b[13;2u\x1b[13;66u\x1b[27;2;13~\r"), ["queue", "queue", "queue", "enter"])
        self.assertEqual(keys("\x1b[27u\x1b[27;65ua"), ["esc", "esc", "a"])
        self.assertEqual(keys("\x1b[1;2A\x1b[97;3u"), [])  # keys nowplaying doesn't use
        for ctrl_c in ("\x1b[99;5u", "\x1b[99;69u"):
            with self.assertRaises(KeyboardInterrupt):
                keys(ctrl_c)

    def test_mac_questions(self):  # what the macOS bridge is asked, for each MPRIS call
        asked = []
        real = mac.bridge.ask
        self.addCleanup(setattr, mac.bridge, "ask", real)
        mac.bridge.ask = lambda **q: asked.append(q) or (["spotify"] if q["op"] == "list" else {"x": 1})
        svc = "org.mpris.MediaPlayer2.spotify"
        self.assertEqual(mac.call(None, None, "ListNames"), (["org.mpris.MediaPlayer2.spotify"],))
        self.assertEqual(mac.call(svc, player.PROPS, "GetAll", "(s)", player.IFACE), ({"x": 1},))
        shuffle = player.Value("b", 1)
        self.assertEqual(mac.call(svc, player.PROPS, "Set", "(ssv)", player.IFACE, "Shuffle", shuffle), ())
        mac.call(svc, player.IFACE, "Seek", "(x)", -5_000_000)
        mac.call(svc, player.IFACE, "SetPosition", "(ox)", "/x", 30_000_000)
        mac.call(svc, player.IFACE, "OpenUri", "(s)", "spotify:track:abc?context=spotify:album:def")
        mac.call(svc, player.IFACE, "OpenUri", "(s)", "spotify:track:abc")
        mac.call(svc, player.IFACE, "PlayPause")
        self.assertIsNone(mac.call("org.mpris.MediaPlayer2.vlc", player.IFACE, "Play"))  # not one it knows
        self.assertEqual(
            asked[2:],
            [
                dict(op="Shuffle", value=1, app="spotify"),
                dict(op="Seek", secs=-5.0, app="spotify"),
                dict(op="SetPosition", secs=30.0, app="spotify"),
                dict(op="OpenUri", uri="spotify:track:abc", context="spotify:album:def", app="spotify"),
                dict(op="OpenUri", uri="spotify:track:abc", context=None, app="spotify"),
                dict(op="PlayPause", app="spotify"),
            ],
        )

    @unittest.skipUnless(common.MAC, "macOS only")
    def test_mac_scripts_run(self):  # osascript takes both; a bad question is answered, not a crash
        b = mac.Bridge()
        self.addCleanup(b.stop)
        self.assertIsInstance(b.ask(op="list"), list)
        self.assertIsNone(b.ask(op="nonsense", app="nobody"))
        self.assertIsInstance(b.ask(op="list"), list)
        listen = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", mac.LISTEN % (1, "[]")], capture_output=True, timeout=30
        )
        self.assertEqual(listen.returncode, 0, listen.stderr)  # its parent is not pid 1: it stops at once

    def test_bmp(self):  # what sips gives on macOS: rows bottom first, each padded to 4 bytes
        def bmp(bits, rows, top_down=False):
            step = bits // 8
            body = b""
            for row in rows if top_down else rows[::-1]:
                line = b"".join(bytes((b, g, r)) + b"\xff" * (step - 3) for r, g, b in row)
                body += line + b"\0" * (-len(line) % 4)
            h = -len(rows) if top_down else len(rows)
            head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
            info = struct.pack("<IiiHHIIiiII", 40, len(rows[0]), h, 1, bits, 0, len(body), 0, 0, 0, 0)
            return head + info + body

        rows = [[(255, 0, 0), (0, 255, 0), (0, 0, 255)], [(1, 2, 3), (4, 5, 6), (7, 8, 9)]]
        for bits in (24, 32):
            for top_down in (False, True):
                self.assertEqual(extras.bmp(bmp(bits, rows, top_down)), rows)

    def test_fold(self):
        for a, b in (
            ("A$AP Rocky", "asap rocky"),
            ("R.E.M.", "rem"),
            ("Motörhead", "motorhead"),
            ("Don't", "dont"),
            ("Mø", "mo"),
            ("日本", "日本"),
        ):
            self.assertEqual(common.fold(a), b)
        self.assertEqual(online.short("Rounds (Special Edition)"), "rounds")
        self.assertEqual(online.short("( )"), online.norm("( )"))

    def test_layout(self):
        real = app.shutil.get_terminal_size
        self.addCleanup(setattr, app.shutil, "get_terminal_size", real)
        for size in ((150, 46), (100, 20), (75, 46), (40, 10), (220, 60)):
            app.shutil.get_terminal_size = lambda: size
            lay = app.Layout("wave", True)
            p = {"Metadata": {"xesam:title": "T" * 90, "mpris:length": 10**8}, "Volume": 1.0}
            lines, _, _ = app.info("a.b.c.d", p, 5, lay, None)
            for l in lines[1:]:
                self.assertLessEqual(common.width(app.ANSI.sub("", l)), lay.text)

    def test_theme(self):
        self.addCleanup(theme.theme.use, theme.catppuccin("mocha"))
        reply = b"\x1b]4;5;rgb:d3/36/82\x07\x1b]10;rgb:8383/9494/9696\x1b\\\x1b]11;rgb:0000/2b2b/3636\x07\x1b[?62;4c"
        self.assertEqual(theme.parse(reply), ((0, 43, 54), (131, 148, 150), {5: (211, 54, 130)}))
        for name in theme.CATPPUCCIN:
            c = theme.catppuccin(name)
            self.assertEqual(theme.derive(c["bg"], c["text"], {}), c)
        vga = {
            i: theme.rgb(h)
            for i, h in enumerate("000000 aa0000 00aa00 aa5500 0000aa aa00aa 00aaaa aaaaaa".split())
        }
        for bg, text in (
            ((0, 0, 0), (170, 170, 170)),
            ((255, 255, 255), (0, 0, 0)),
            ((0, 43, 54), (131, 148, 150)),
        ):
            for ansi in (vga, {}):
                c = theme.derive(bg, text, ansi)
                for k in ("accent", "second", "good", "warn", "dim"):
                    self.assertGreaterEqual(theme.contrast(c[k], bg), 2.5, (k, bg))
                self.assertGreater(theme.contrast(c["text"], c["sel"]), 3)
                theme.theme.use(c)
                self.assertTrue(designs.d_led([3] * 20, [], 4, 40, {}))

    def test_bright_shades(self):
        dark = {i: theme.rgb("458588") for i in range(1, 7)} | {i: theme.rgb("83a598") for i in range(9, 15)}
        self.assertEqual(theme.derive((40, 40, 40), (235, 219, 178), dark)["second"], theme.rgb("83a598"))
        light = {i: theme.rgb("268bd2") for i in range(1, 7)} | {i: theme.rgb("586e75") for i in range(9, 15)}
        self.assertEqual(theme.derive((253, 246, 227), (101, 123, 131), light)["second"], theme.rgb("268bd2"))

    def test_konsole_scheme(self):
        home = tempfile.mkdtemp(prefix="nowplaying-data-")
        os.makedirs(home + "/konsole")
        with open(home + "/konsole/My.colorscheme", "w") as f:
            f.write(
                "[Background]\nColor=1,2,3\n\n[Color5]\nBold=false\nColor=9,8,7\n\n[Color5Intense]\nColor=6,6,6\n\n[Foreground]\nColor=200,200,200\n"
            )
        with unittest.mock.patch.dict(os.environ, XDG_DATA_HOME=home, XDG_DATA_DIRS="/nowhere"):
            self.assertEqual(theme.konsole_scheme((1, 2, 3), (200, 200, 200)), {5: (9, 8, 7), 13: (6, 6, 6)})
            self.assertEqual(theme.konsole_scheme((1, 2, 4), (200, 200, 200)), {})

    def test_snappy(self):
        self.assertEqual(spotify_db.unsnappy(b"\x0a" + b"\x04ab" + bytes([2 | 7 << 2, 2, 0])), b"ab" * 5)

    def test_designs(self):
        for d in designs.DESIGNS:
            for chars, half in ((90, 12), (21, 1)):
                n = d["n"](chars, 2 * half)
                vals = [1 + i % d["maxv"](half) for i in range(n)]
                memo = {}
                if "feed" in d:
                    [d["feed"](memo, vals, vals) for _ in range(9)]
                out = d["draw"](vals, vals, half, chars, memo)
                self.assertEqual(len(out), 2 * half)
                for l in out:
                    self.assertEqual(common.width(app.ANSI.sub("", l)), chars)

    def test_lyrics(self):
        times, lines = extras.parse({"syncedLyrics": "[00:02.00] b\n[00:01.00] a"})
        self.assertEqual((times, lines), ([1, 2], ["a", "b"]))

    def cava(self, scripts):  # each start runs the next script instead of cava
        real = cava.launch
        self.addCleanup(setattr, cava, "launch", real)
        self.used = []

        def launch(bars, top, stereo, method):
            self.used.append(method)
            return subprocess.Popen(
                ["sh", "-c", scripts[len(self.used) - 1]], stdout=subprocess.PIPE, bufsize=0
            )

        cava.launch = launch
        cava.Cava.methods = ["pipewire", "pulse"]
        return cava.Cava(2, 8, False)

    def test_cava_comes_back(self):
        c = self.cava(['echo "1;2"', 'echo "1;2"; sleep 5'])
        self.assertEqual(c.read()[0], [1, 2])
        self.assertIsNone(c.read())
        self.assertIsNone(c.proc)
        c.retry = 0.01
        c.check()
        self.assertEqual(c.read()[0], [1, 2])
        c.stop()
        self.assertEqual(self.used, ["pipewire", "pipewire"])

    def test_other_sound_system(self):
        c = self.cava(["exit 1", 'echo "3;4"; sleep 5'])
        self.assertIsNone(c.read())
        c.retry = 0.01
        c.check()
        self.assertEqual(c.read()[0], [3, 4])
        c.stop()
        self.assertEqual(self.used, ["pipewire", "pulse"])

    def test_finds_every_spotify(self):
        for kind in ("/.var/app/com.spotify.Client/cache", "/snap/spotify/common/.cache"):
            home = tempfile.mkdtemp(prefix="nowplaying-home-")
            db = home + kind + "/spotify/Users/me-user/primary.ldb"
            os.makedirs(db)
            with unittest.mock.patch.dict(os.environ, HOME=home):
                self.assertEqual(spotify_db.database(), db)


if __name__ == "__main__":
    unittest.main()
