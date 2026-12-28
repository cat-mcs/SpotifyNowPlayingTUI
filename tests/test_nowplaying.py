# Tests for nowplaying: python3 -m unittest
# A fake player stands in for Spotify, so running them never touches the music; nothing is fetched from the web.
import concurrent.futures
import io
import json
import multiprocessing
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import types
import unittest
import unittest.mock
import urllib.error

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
ALBUM = "spotify:album:" + tid(77)


class FakeSpotify:
    """Songs 1-9 in a playlist. As the real one, in its own words in Player.open_in_list: of two requests for a song in
    a list the first fails and unloads the list, unavailable songs are counted and then left out, and with shuffle on
    the first place means any song. Some songs are reported under the id of another copy. deaf: it only opens whole
    lists; broken: not even those."""

    def __init__(self, missing=(), copies=None, deaf=False, broken=False):
        self.missing, self.copies, self.log = set(missing), copies or {}, []
        self.deaf, self.broken, self.ready, self.list = deaf, broken, False, "another list"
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
            self.open(args[0])
        return ()

    def open(self, uri):
        there = [tid(n) for n in range(1, 10) if tid(n) not in self.missing]
        if uri == CTX:
            if self.broken:
                return
            song, self.list, self.ready = there[0], CTX, False
        elif "?context=" in uri:
            self.ready = not self.ready
            if self.ready or self.deaf:
                self.list = None
                return
            at = int(uri.split("?")[0][-22:]) - 1
            song, self.list = there[4 if not at and self.p["Shuffle"] else min(at, len(there) - 1)], CTX
        else:
            song, self.list = uri[-22:], None
        self.song, self.p["Position"] = self.copies.get(song, song), 0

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
        pl.songs = lambda context: [tid(n) for n in range(1, 10)]
        pl.gone = lambda t: t in fake.missing
        return fake, pl

    def open(self, pl, song, following=False, here=True):
        pl.request += 1
        pl.open(pl.cur[0], pl.request, song, CTX, following, here)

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

    def test_song_after_unavailable_ones(self):  # Spotify starts a later one if asked for the song itself
        fake, pl = self.make(missing=[tid(2), tid(4)])
        for shuffle in (False, True):
            fake.p["Shuffle"] = shuffle
            for n in (3, 7, 9, 1):
                self.open(pl, tid(n))
                self.assertEqual((fake.song, fake.list, fake.ready), (tid(n), CTX, False), (n, shuffle))
        self.assertEqual(fake.count("OpenUri"), 16)  # right at the first go

    @unittest.skipIf(common.MAC, "only Spotify on Linux can't start them in their list")
    def test_liked_song_is_asked_for_alone(self):
        fake, pl = self.make()
        pl.request += 1
        pl.open(pl.cur[0], pl.request, tid(5), "spotify:user:me:collection", True)
        self.assertEqual(fake.log, [("OpenUri", "spotify:track:" + tid(5))])

    def test_unavailable_song_not_known_about(self):  # it lands elsewhere, and makes up for that
        fake, pl = self.make(missing=[tid(2)])
        pl.gone = lambda t: False
        self.open(pl, tid(5))
        self.assertEqual((fake.song, fake.list), (tid(5), CTX))

    def test_first_song_with_shuffle_on(self):
        fake, pl = self.make()
        fake.p["Shuffle"] = True
        pl.cur = player.pick()
        pl.play(tid(1), CTX, False)
        end = time.monotonic() + 8
        while not (fake.song == tid(1) and fake.p["Shuffle"]) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual((fake.song, fake.list, fake.p["Shuffle"]), (tid(1), CTX, True))
        pl.request += 1  # stop holding shuffle

    def test_song_keeps_its_playlist(self):  # never the song alone while the list can be opened
        fake, pl = self.make(deaf=True)
        self.open(pl, tid(3))
        self.assertEqual(fake.list, CTX)
        self.assertNotIn(("OpenUri", "spotify:track:" + tid(3)), fake.log)

    def test_song_alone_is_the_last_resort(self):
        fake, pl = self.make(deaf=True, broken=True)
        self.open(pl, tid(3))
        self.assertEqual((fake.song, fake.list), (tid(3), None))

    def test_song_that_is_on_without_its_list(self):  # seeking to the start would leave nothing after it
        for how in ("ended", "another list", "half asked for"):
            fake, pl = self.make()
            fake.song, fake.list = tid(3), None
            fake.p["Position"] = 200_000_000 if how == "ended" else 5_000_000
            pl.half = how == "half asked for"
            self.open(pl, tid(3), here=how != "another list")
            self.assertEqual((fake.song, fake.list, fake.count("SetPosition")), (tid(3), CTX, 0), how)

    def test_missing_song_is_refused(self):
        fake, pl = self.make(missing=[tid(3)])
        said = []
        pl.gone = lambda t: False
        pl.playable = lambda t: t not in fake.missing
        pl.refused = said.append
        self.open(pl, tid(3))
        self.assertEqual((said, fake.count("OpenUri"), fake.list), ([tid(3)], 2, CTX))

    def test_missing_song_nobody_knows_about(self):
        fake, pl = self.make(missing=[tid(3)])
        pl.gone = lambda t: False
        self.open(pl, tid(3))
        self.assertLessEqual(fake.count("OpenUri"), 6)
        self.assertEqual((fake.list, fake.ready), (CTX, False))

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
        self.addCleanup(common.save_text, "tab", "playlists")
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
        albums = [
            dict(kind="album", name="Quiet", artist="Band", uri=ALBUM, ids=ids[4:7], type="EP"),
            dict(
                kind="album", name="Far", artist="Other", uri="spotify:album:" + tid(78), ids=[], type="album"
            ),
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
            spotify_db.json.dumps(dict(tag="x", rows=rows, albums=albums))
            + "\n"
            + spotify_db.json.dumps(tracks)
            + "\n",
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

    @unittest.skipIf(common.MAC, "only Spotify on Linux plays them alone")
    def test_liked_songs_go_on(self):  # Spotify plays nothing after a song picked there: the queue does
        pane, q = self.pane, self.pane.queue
        uri = "spotify:user:me:collection"
        pane.local.lists = {uri: ("Liked Songs", [tid(5), tid(1), tid(6), tid(8)])}
        pane.play(tid(5), uri, False)
        self.assertEqual(self.sent.pop()[:2], (tid(5), uri))
        self.tick(5, 100)
        self.assertEqual(self.sent, [])
        self.tick(5, 1)
        self.assertEqual(self.sent.pop()[:2], (tid(6), uri))  # 1 is missing
        q.moved -= 9
        self.tick(6, 100)
        self.assertTrue(q.skip())  # the next key
        self.assertEqual(self.sent.pop()[:2], (tid(8), uri))
        q.moved -= 9
        self.tick(9, 100)  # something else was picked: leave it alone
        self.tick(9, 1)
        self.assertEqual((self.sent, q.skip()), ([], False))
        pane.play(None, uri, False)
        self.assertEqual(self.sent.pop()[0], tid(5))  # the whole list, in order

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

    def test_albums_tab(self):
        pane = self.pane

        def shown():
            return app.ANSI.sub("", "".join(self.draw()))

        pane.key("4")
        self.assertEqual((pane.tab, pane.focus), ("albums", "side"))
        self.assertEqual(self.names()[2:], ["Quiet", "Far"])
        self.assertEqual(pane.opened, ALBUM)  # the playlist that was open gives way to the first album
        self.assertIn("Quiet  Band", shown())  # the artist after the name
        self.assertIn("EP  Quiet", shown())
        self.assertIn("Song 5", shown())
        pane.key("o")
        self.assertEqual(self.sent.pop()[1:4], (ALBUM, False, tid(5)))
        pane.key("j")  # not in the app's database: its page is asked for
        self.assertIn("Loading…", shown())
        far = "spotify:album:" + tid(78)
        self.assertEqual(pane.lib.asked, far)
        pane.lib.lists[far] = (time.monotonic(), ("Far", [tid(201)]))
        pane.lib.version += 1
        self.assertIn("Hoppípolla", shown())
        pane.key("/")
        for c in "oth":  # by artist too
            pane.key(c)
        self.assertEqual(self.names(), ["Far"])
        pane.key("esc")
        pane.key("2")
        self.assertEqual((pane.tab, self.names()[2], pane.opened), ("playlists", "Mix", CTX))
        pane.click(12, 0)  # the tabs, at the top of the left column
        self.assertEqual(pane.tab, "albums")
        pane.click(3, 0)
        self.assertEqual((pane.tab, common.load_text("tab")), ("playlists", "playlists"))

    def test_tabs_of_different_lengths(self):  # the row selected in one may be past the end of the other
        pane = self.pane
        pane.show("now")
        pane.focus = "side"
        pane.ssel = 5  # the folder 'old'
        pane.key("4")
        self.assertEqual(pane.side()[pane.ssel]["name"], "Playing now")
        self.draw()
        pane.key("2")
        pane.show("open", "last")
        pane.point()
        pane.local.saved = {}
        pane.key("4")
        self.assertEqual(self.names(), ["Playing now", "Search"])
        self.draw()

    def test_open_list_disappears(self):
        pane = self.pane
        pane.focus = "side"
        pane.show("open", "last")
        pane.point()
        pane.local.rows = pane.local.rows[:1]
        pane.local.version += 1
        self.draw()
        pane.key("k")
        self.draw()

    def test_copy_is_found_in_the_list(self):
        self.pane.lib.ctx = CTX
        self.pane.cur = tid(44)
        self.assertEqual(self.pane.playing_row(self.pane.view()), 3)

    def test_lines_fill_their_width(self):
        for l in self.draw():
            self.assertLessEqual(common.width(re.sub(r"\x1b\[[0-9;]*[mG]", "", l)), 100)

    def test_e_queues(self):  # shift+enter is a plain enter in many terminals
        self.pane.sel = 7
        self.pane.key("e")
        self.assertEqual([e["tid"] for e in self.pane.queue.items], [tid(8)])

    def test_search_keeps_the_screen_moving(self):  # a big library takes a second: never wait for it
        pane, real = self.pane, self.pane.local.search
        pane.local.search = lambda q: time.sleep(0.3) or real(q)
        pane.key("3")
        for c in "beyonce":
            pane.key(c)
        t = time.monotonic()
        self.draw()
        self.assertLess(time.monotonic() - t, 0.2)
        end = time.monotonic() + 5
        while "Halo" not in "".join(self.draw()) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertIn("Halo", "".join(self.draw()))

    def test_typing_stops_when_the_pane_goes(self):
        pane = self.pane
        pane.focus = "side"
        pane.key("/")
        pane.key("x")
        pane.stop_typing()
        self.assertEqual((pane.typing, pane.sfilter), (None, ""))
        self.assertFalse(pane.key("q"))  # the player's key again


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
        # ctrl+z, also with caps lock on
        self.assertEqual(keys("\x1b[122;5u\x1b[122;69u"), ["suspend", "suspend"])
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

    def test_library_grows_without_a_band(
        self,
    ):  # lyrics hidden and no spectrum: the info needs only its rows
        real = app.shutil.get_terminal_size
        self.addCleanup(setattr, app.shutil, "get_terminal_size", real)
        for size in ((130, 40), (90, 32), (220, 60), (100, 28)):
            app.shutil.get_terminal_size = lambda: size
            band, none = app.Layout("lyrics", True), app.Layout(None, True)
            self.assertEqual((none.box[0], none.box[2]), (3, size[0] - 4), size)  # underneath, all the width
            self.assertEqual(none.rows, none.head + 3)  # the info, a rule, a blank line, the keys
            self.assertEqual(none.box[1] + none.box[3] - 1, size[1])  # and down to the bottom
            self.assertGreater(none.box[2] * none.box[3], band.box[2] * band.box[3], size)
            if none.art:  # the cover ends where the rules do, however wide the window
                self.assertEqual(none.text + 2 + none.art, none.w, size)
            p = {"Metadata": {"xesam:title": "T" * 300, "mpris:length": 10**8}, "Volume": 1.0}
            for l in app.info("a.b.c.d", p, 5, none, None)[0][1:]:
                self.assertLessEqual(common.width(app.ANSI.sub("", l)), none.text)
        app.shutil.get_terminal_size = lambda: (150, 24)  # too short to stack: beside it, as before
        self.assertTrue(app.Layout(None, True).side)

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

    ORANGE_AND_BLUE = [[(240, 140, 40)] * 48] * 30 + [[(30, 60, 160)] * 48] * 18

    def test_cover_hues(self):  # the main vivid colours of a cover; none from a black-and-white one
        got = theme.hues(self.ORANGE_AND_BLUE)
        self.assertEqual(len(got), 2)
        self.assertTrue(40 < got[0][2] < 75 and 230 < got[1][2] < 290, got)  # orange first, then blue
        self.assertEqual(theme.hues([[(v, v, v) for v in range(0, 240, 5)]] * 48), [])

    def test_tint_keeps_the_theme(self):  # the cover's hue, the theme's lightness, readable on its background
        found = theme.hues(self.ORANGE_AND_BLUE)
        vga = {
            i: theme.rgb(h)
            for i, h in enumerate("000000 aa0000 00aa00 aa5500 0000aa aa00aa 00aaaa aaaaaa".split())
        }
        palettes = [theme.catppuccin(n) for n in theme.CATPPUCCIN]
        palettes += [
            theme.derive((0, 0, 0), (170, 170, 170), vga),
            theme.derive((253, 246, 227), (101, 123, 131), vga),
        ]
        for base in palettes:
            t = theme.tint(base, found)
            for k in ("bg", "text", "good", "warn", "dim", "off"):
                self.assertEqual(t[k], base[k], k)  # the background, and playing / paused, stay as they were
            self.assertGreaterEqual(theme.contrast(t["accent"], t["bg"]), 3)
            self.assertGreaterEqual(theme.contrast(t["second"], t["bg"]), 3)
            self.assertGreater(theme.contrast(t["text"], t["sel"]), 3)
            self.assertEqual(len(t["grad"]), len(base["grad"]))
            if base in palettes[:4]:  # Catppuccin: the same lightness, in the cover's hue
                self.assertAlmostEqual(theme.lch(t["accent"])[0], theme.lch(base["accent"])[0], delta=0.03)
                self.assertLess(abs(theme.lch(t["accent"])[2] - found[0][2]), 15)
        self.assertIs(theme.tint(palettes[0], []), palettes[0])  # black and white: the theme as it is

    def tinted(self, mode, loaded=True):  # an App with just what follow_cover() needs, the screen in a string
        self.addCleanup(theme.theme.show, theme.theme.base)
        self.addCleanup(vars(theme.theme).pop, "from_terminal", None)
        a = app.App.__new__(app.App)
        found = theme.hues(self.ORANGE_AND_BLUE)
        a.cover = types.SimpleNamespace(tint=lambda url: (bool(loaded), found if loaded else []))
        a.tinting, a.wanted, a.fade, a.shown, a.fading, a.painted = mode, None, None, None, False, False
        a.memo, a.pane = {"cg": 1, "trail": 2}, types.SimpleNamespace(cache={"main": 1})
        a.lay, a.spectrum, a.player = types.SimpleNamespace(box=None), False, None
        out = io.StringIO()
        patch = unittest.mock.patch.object(app.sys, "stdout", out)
        patch.start()
        self.addCleanup(patch.stop)
        return a, found, out

    def faded(self, a):  # the fade, done
        a.follow_cover("cover")
        if a.fade:
            a.fade = a.fade[0], a.fade[1], a.fade[2] - a.FADE
        a.follow_cover("cover")

    def test_colours_follow_the_cover(self):
        loaded = []
        a, found, out = self.tinted("cover", loaded)
        base = theme.theme.base
        a.follow_cover("cover")  # still loading: the colours stay as they are
        self.assertEqual(theme.theme.accent, base["accent"])
        loaded.append(1)
        a.follow_cover("cover")
        start, end, at = a.fade
        a.fade = start, end, at - a.FADE / 2  # halfway
        a.follow_cover("cover")
        self.assertTrue(a.fading)
        self.assertNotIn(theme.theme.accent, (base["accent"], end["accent"]))
        a.fade = start, end, at - a.FADE
        a.follow_cover("cover")
        self.assertEqual((theme.theme.accent, a.fading), (theme.tint(base, found)["accent"], False))
        self.assertEqual((a.memo, a.pane.cache), ({"trail": 2}, {}))  # the spectrum's colours are made again
        self.assertEqual((theme.theme.bg, out.getvalue()), (base["bg"], ""))  # the background: yours
        a.on_key("c")  # the terminal didn't say what its background is: straight to off, and remembered
        self.assertEqual((a.tinting, common.load_text("tint")), ("off", "off"))
        self.faded(a)
        self.assertEqual(theme.theme.accent, base["accent"])
        theme.theme.from_terminal = True
        a.on_key("c")
        a.on_key("c")
        self.assertEqual(common.load_text("tint"), "background")

    def test_background(self):  # the window's own background takes the cover's hue, and is given back
        a, found, out = self.tinted("background")
        base = theme.theme.base
        konsole = unittest.mock.patch.dict(app.os.environ)  # whatever terminal the tests run in
        konsole.start()
        self.addCleanup(konsole.stop)
        app.os.environ.pop("KONSOLE_VERSION", None)
        self.faded(a)
        # the terminal didn't say what its background is: the cover's hue for the text only
        self.assertEqual(
            (theme.theme.accent, theme.theme.bg), (theme.tint(base, found)["accent"], base["bg"])
        )
        self.assertEqual(out.getvalue(), "")
        theme.theme.from_terminal = True
        self.faded(a)
        want = theme.tint_background(base, found)
        self.assertEqual((theme.theme.bg, theme.theme.accent), (want["bg"], want["accent"]))
        self.assertIn(app.SET_BG % want["bg"], out.getvalue())  # the terminal's setting, not painted cells
        self.assertNotIn("\x1b[48;", out.getvalue())
        a.on_key("c")  # off: the terminal gets its own background back
        self.faded(a)
        self.assertTrue(out.getvalue().endswith(app.RESET_BG))
        self.assertEqual((theme.theme.bg, a.painted), (base["bg"], False))

    def test_background_in_konsole(self):  # which takes #rrggbb only, and has no way to ask for its own back
        a, found, out = self.tinted("background")
        base = theme.theme.base
        theme.theme.from_terminal = True
        with unittest.mock.patch.dict(app.os.environ, KONSOLE_VERSION="260803"):
            self.faded(a)
            want = theme.tint_background(base, found)["bg"]
            self.assertTrue(out.getvalue().endswith("\x1b]11;#%02x%02x%02x\x1b\\" % want))
            a.unpaint()
        self.assertTrue(out.getvalue().endswith("\x1b]11;#%02x%02x%02x\x1b\\" % base["bg"]))
        self.assertNotIn("rgb:", out.getvalue())

    def test_background_colours(
        self,
    ):  # readable on it; as light as the theme's background, in the cover's hue
        found = theme.hues(self.ORANGE_AND_BLUE)
        vga = {
            i: theme.rgb(h)
            for i, h in enumerate("000000 aa0000 00aa00 aa5500 0000aa aa00aa 00aaaa aaaaaa".split())
        }
        palettes = [theme.catppuccin(n) for n in theme.CATPPUCCIN]
        palettes += [
            theme.derive((0, 0, 0), (170, 170, 170), vga),
            theme.derive((253, 246, 227), (101, 123, 131), vga),
        ]
        for base in palettes:
            t = theme.tint_background(base, found)
            self.assertAlmostEqual(theme.lch(t["bg"])[0], theme.lch(base["bg"])[0], delta=0.01)
            if theme.lch(base["bg"])[0] > 0.05:  # pure black has no hue to take, and stays black
                self.assertLess(abs(theme.lch(t["bg"])[2] - found[0][2]), 20)
            for k in ("accent", "second", "good", "warn"):
                self.assertGreaterEqual(theme.contrast(t[k], t["bg"]), 3, (k, base["bg"]))
            self.assertGreater(theme.contrast(t["text"], t["sel"]), 3)
        self.assertIs(theme.tint_background(palettes[0], []), palettes[0])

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

    def test_saved_albums(self):  # in the app's database: newest first, with their songs where it has them
        def num(n):
            out = b""
            while n > 127:
                out, n = out + bytes([n & 127 | 128]), n >> 7
            return out + bytes([n])

        def pb(*fs):  # (number, int or bytes), as protobuf
            return b"".join(
                num(n << 3) + num(v) if isinstance(v, int) else num(n << 3 | 2) + num(len(v)) + v
                for n, v in fs
            )

        def key(prefix, n):
            return prefix + b"$spotify:album:" + tid(n).encode() + b"#"

        def saved(n, name, when):
            return pb((1, b"spotify:album:" + tid(n).encode()), (2, name), (5, b"Band"), (6, when))

        songs = [n.to_bytes(16, "big") for n in (5, 6)]
        record = pb((2, b"Quiet"), (4, 4), (11, pb((1, 1), *((3, pb((1, g))) for g in songs))))
        db = {
            key(spotify_db.SAVED, 1): saved(1, b"Old", 100),
            key(spotify_db.SAVED, 2): saved(2, b"Quiet", 200),
            key(spotify_db.ALBUM, 2): pb((1, b"x"), (2, pb((2, record)))),
        }
        _, albums, _ = spotify_db.build(db)
        self.assertEqual(
            [(a["name"], a["artist"], a["type"], a["ids"]) for a in albums],
            [("Quiet", "Band", "EP", [spotify_db.track_id(g) for g in songs]), ("Old", "Band", "album", [])],
        )

    def test_newest_of_each_key(self):  # over several files, read here or by other processes
        d = tempfile.mkdtemp()

        def log(name, seq, puts):  # one write batch, as LevelDB logs it; None deletes
            body = struct.pack("<QI", seq, len(puts))
            for k, v in puts:
                body += bytes([v is not None, len(k)]) + k + (bytes([len(v)]) + v if v is not None else b"")
            with open(os.path.join(d, name), "wb") as f:
                f.write(struct.pack("<IHB", 0, len(body), 1) + body)

        a, b, c = b"!pl#slc#a", b"!pl#slc#b", b"!pl#slc#c"
        log("000001.log", 10, [(a, b"old"), (b, b"kept"), (c, b"gone"), (b"!other", b"x")])
        log("000002.log", 20, [(a, b"new")])
        log("000003.log", 30, [(c, None)])
        want = {a: b"new", b: b"kept"}
        self.assertEqual(spotify_db.load(d, spotify_db.LISTS), want)
        spawn = multiprocessing.get_context("spawn")
        with concurrent.futures.ProcessPoolExecutor(2, spawn) as pool:
            self.assertEqual(spotify_db.load(d, spotify_db.LISTS, pool), want)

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

    def test_lyrics_of_unknown_length(self):  # lrclib answers 400 to 'get' without a length: search instead
        asked = []

        def fetch(url, limit, agent):
            asked.append(url)
            if "/api/get" in url:
                raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
            return json.dumps([{"duration": 200, "syncedLyrics": "[00:01.00] hi"}]).encode()

        with unittest.mock.patch.object(extras, "fetch", fetch):
            ly = extras.Lyrics()
            ly.load(("Song", "Band", 0), "")
            self.assertEqual(ly.store[("Song", "Band", 0)], ([1.0], ["hi"]))
            self.assertEqual([u for u in asked if "/api/get" in u], [])
            ly.load(
                ("Song", "Band", 100), "LP"
            )  # refused: no lyrics, rather than 'could not reach' and again
            self.assertEqual(ly.store[("Song", "Band", 100)], "No lyrics for this track")

    def test_saves_from_many_threads(self):  # each its own temporary file: never a mix of two
        for _ in range(20):
            texts = [json.dumps(list(range(k, k + 20000))) for k in range(6)]
            threads = [threading.Thread(target=common.save_text, args=("race.json", t)) for t in texts]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertIn(common.load_text("race.json"), texts)
        self.assertEqual([f for f in os.listdir(common.CACHE_DIR) if f.endswith(".tmp")], [])

    def test_only_the_spotify_app_is_spotify(self):
        for name, yes in (
            ("org.mpris.MediaPlayer2.spotify", True),
            ("org.mpris.MediaPlayer2.spotify.instance7", True),
            ("org.mpris.MediaPlayer2.spotifyd", False),
            ("org.mpris.MediaPlayer2.spotify_player", False),
            (None, False),
        ):
            self.assertEqual(player.is_spotify(name), yes, name)

    def test_suspend(self):  # ctrl+z: the terminal is given back before stopping, and taken again after
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.addCleanup(signal.signal, signal.SIGTSTP, signal.getsignal(signal.SIGTSTP))
        a = app.App.__new__(app.App)
        a.fd, a.old, a.dirty, a.cover = slave, termios.tcgetattr(slave), False, unittest.mock.Mock()
        a.painted = False
        out, seen = io.StringIO(), []

        def kill(pid, sig):
            seen.append((sig, signal.getsignal(sig), out.getvalue()))

        with (
            unittest.mock.patch.object(app.os, "kill", kill),
            unittest.mock.patch.object(app.sys, "stdout", out),
        ):
            a.suspend()
        sig, handler, before = seen[0]
        self.assertEqual((sig, handler), (signal.SIGTSTP, signal.SIG_DFL))
        self.assertTrue(before.endswith(app.SCREEN_OFF))
        self.assertTrue(out.getvalue().endswith(app.SCREEN_ON))
        self.assertEqual(signal.getsignal(signal.SIGTSTP), a.suspend)
        self.assertTrue(a.dirty)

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

    def test_cava_settings_are_private_and_go(self):
        bin_ = tempfile.mkdtemp(prefix="nowplaying-bin-")
        with open(bin_ + "/cava", "w") as f:
            f.write('#!/bin/sh\necho "1;2"\nsleep 5\n')
        os.chmod(bin_ + "/cava", 0o755)
        cava.Cava.methods = ["pipewire", "pulse"]
        with unittest.mock.patch.dict(os.environ, PATH=bin_ + os.pathsep + os.environ["PATH"]):
            c = cava.Cava(2, 8, False)
        self.addCleanup(c.stop)
        conf = c.proc.conf
        self.assertEqual(os.stat(conf).st_mode & 0o777, 0o600)
        self.assertEqual(c.read()[0], [1, 2])
        self.assertFalse(os.path.exists(conf))  # read on starting: no need to keep it

    def test_finds_every_spotify(self):
        for kind in ("/.var/app/com.spotify.Client/cache", "/snap/spotify/common/.cache"):
            home = tempfile.mkdtemp(prefix="nowplaying-home-")
            db = home + kind + "/spotify/Users/me-user/primary.ldb"
            os.makedirs(db)
            with unittest.mock.patch.dict(os.environ, HOME=home):
                self.assertEqual(spotify_db.database(), db)


if __name__ == "__main__":
    unittest.main()
