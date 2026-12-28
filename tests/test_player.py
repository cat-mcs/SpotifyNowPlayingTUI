import json
import subprocess
import types
import unittest
from unittest.mock import patch

from nowplaying import common, mac, player

from . import Case, FakeTime, at_once, tid

LIST = "spotify:playlist:" + tid(99)
SONGS = [tid(n) for n in range(1, 10)]


class FakeSpotify:
    """Has SONGS in a list, and the faults that Request.open_in_list() describes: of two requests for a song
    in a list the first fails and unloads the list, unavailable songs are counted and then left out, and with
    shuffle on the first place means any song. Some songs are reported under the id of another copy. deaf: it
    only opens whole lists; broken: not even those."""

    def __init__(self, missing=(), copies=None, deaf=False, broken=False):
        self.missing, self.copies, self.deaf, self.broken = set(missing), copies or {}, deaf, broken
        self.p = {"PlaybackStatus": "Playing", "Shuffle": False, "LoopStatus": "None", "Position": 5_000_000}
        self.song, self.list, self.ready, self.log = tid(50), "another list", False, []

    def players(self):
        return ["spotify"]

    def props(self, name):
        song = {"mpris:trackid": "/com/spotify/track/" + self.song, "mpris:length": 200_000_000}
        return {**self.p, "Metadata": song}

    def put(self, name, prop, value):
        self.p[prop] = value

    def do(self, name, method, *args):
        self.log.append((method, *args))
        if method == "OpenUri":
            self.open(*args)

    def open(self, uri):
        there = [song for song in SONGS if song not in self.missing]
        if uri == LIST:
            if self.broken:
                return
            song, self.list, self.ready = there[0], LIST, False
        elif "?context=" in uri:
            self.ready = not self.ready
            if self.ready or self.deaf:
                self.list = None
                return
            at = SONGS.index(uri.split("?")[0][-22:])
            song, self.list = there[4 if not at and self.p["Shuffle"] else min(at, len(there) - 1)], LIST
        else:
            song, self.list = uri[-22:], None
        self.song, self.p["Position"] = self.copies.get(song, song), 0

    def count(self, method):
        return sum(call[0] == method for call in self.log)


class Playing(Case):
    def setUp(self):
        self.patch(player, MAC=False, time=FakeTime(), background=at_once)

    def start(self, **faults):
        fake = FakeSpotify(**faults)
        self.patch(player, backend=fake)
        self.said = []
        lib = types.SimpleNamespace(
            gone=lambda t: t in fake.missing, playable=lambda t: t not in fake.missing
        )
        lib.same = lambda t: {t, fake.copies.get(t, t)}
        me = player.Player(lib)
        me.refused = self.said.append
        me.cur = player.pick()
        return fake, me

    def test_song_in_a_list(self):
        fake, me = self.start()
        me.play(tid(3), LIST, SONGS)
        self.assertEqual((fake.song, fake.list, fake.count("OpenUri")), (tid(3), LIST, 2))

    def test_whole_list_starts_at_a_playable_song(self):
        fake, me = self.start(missing=[tid(1)])
        me.play(None, LIST, SONGS)
        self.assertEqual((fake.song, fake.list), (tid(2), LIST))

    def test_next_song(self):  # no need to load the list again, if that works
        fake, me = self.start()
        me.play(tid(3), LIST, SONGS, following=True)
        self.assertEqual((fake.log[0], fake.song, fake.list), (("Next",), tid(3), LIST))

    def test_another_copy_counts_as_the_song(self):
        fake, me = self.start(copies={tid(3): tid(33)})
        me.play(tid(3), LIST, SONGS)
        self.assertEqual((fake.song, fake.count("OpenUri")), (tid(33), 2))
        me.play(tid(3), LIST, SONGS)
        self.assertEqual(fake.log[-1], ("SetPosition", "/com/spotify/track/" + tid(33), 0))

    def test_song_after_unavailable_ones(self):  # Spotify starts a later one if asked for the song itself
        fake, me = self.start(missing=[tid(2), tid(4)])
        for shuffle in (False, True):
            for n in (3, 7, 9, 1):
                fake.p["Shuffle"] = shuffle
                me.play(tid(n), LIST, SONGS)
                self.assertEqual((fake.song, fake.list, fake.ready), (tid(n), LIST, False), (n, shuffle))
                self.assertEqual(fake.p["Shuffle"], shuffle)
        self.assertEqual(fake.count("OpenUri"), 16)  # right at the first go

    def test_liked_song_is_asked_for_alone(self):
        fake, me = self.start()
        me.play(tid(5), "spotify:user:me:collection", SONGS, following=True)
        self.assertEqual(fake.log, [("OpenUri", "spotify:track:" + tid(5))])

    def test_unavailable_song_not_known_about(self):  # it lands elsewhere, and makes up for that
        fake, me = self.start(missing=[tid(2)])
        me.lib.gone = lambda t: False
        me.play(tid(5), LIST, SONGS)
        self.assertEqual((fake.song, fake.list), (tid(5), LIST))

    def test_song_keeps_its_list(self):  # never the song alone while the list can be opened
        fake, me = self.start(deaf=True)
        me.play(tid(3), LIST, SONGS)
        self.assertEqual(fake.list, LIST)
        self.assertNotIn(("OpenUri", "spotify:track:" + tid(3)), fake.log)

    def test_song_alone_is_the_last_resort(self):
        fake, me = self.start(deaf=True, broken=True)
        me.play(tid(3), LIST, SONGS)
        self.assertEqual((fake.song, fake.list), (tid(3), None))

    def test_song_that_is_on_without_its_list(self):  # going to its start would leave nothing after it
        for how in ("ended", "another list", "half asked for"):
            fake, me = self.start()
            fake.song, fake.list = tid(3), None
            fake.p["Position"] = 200_000_000 if how == "ended" else 5_000_000
            me.half = how == "half asked for"
            me.play(tid(3), LIST, SONGS, here=how != "another list")
            self.assertEqual((fake.song, fake.list, fake.count("SetPosition")), (tid(3), LIST, 0), how)

    def test_missing_song_is_refused(self):
        fake, me = self.start(missing=[tid(3)])
        me.lib.gone = lambda t: False
        me.play(tid(3), LIST, SONGS)
        self.assertEqual((self.said, fake.count("OpenUri"), fake.list), ([tid(3)], 2, LIST))

    def test_missing_song_nobody_knows_about(self):
        fake, me = self.start(missing=[tid(3)])
        me.lib.gone, me.lib.playable = lambda t: False, lambda t: True
        me.play(tid(3), LIST, SONGS)
        self.assertLessEqual(fake.count("OpenUri"), 6)
        self.assertEqual((fake.list, fake.ready), (LIST, False))

    def test_newer_pick_wins(self):
        fake, me = self.start()
        old = player.Request(me, tid(3), LIST, SONGS, False, False)
        me.play(tid(4), LIST, SONGS)
        old.run()
        self.assertEqual((fake.song, fake.count("OpenUri")), (tid(4), 2))

    def test_repeat_song_survives_a_skip(self):
        fake, me = self.start()
        fake.p["LoopStatus"] = "Track"
        me.keep_repeat(*player.pick())
        fake.song = tid(51)
        me.keep_repeat(*player.pick())  # the new song is seen first, the drop after it
        fake.p["LoopStatus"] = "Playlist"
        me.keep_repeat(*player.pick())
        self.assertEqual(fake.p["LoopStatus"], "Track")

    def test_repeat_switched_off_in_spotify(self):
        fake, me = self.start()
        fake.p["LoopStatus"] = "Track"
        me.keep_repeat(*player.pick())
        player.time.now += 3
        me.keep_repeat(*player.pick())
        fake.p["LoopStatus"] = "None"
        me.keep_repeat(*player.pick())
        self.assertEqual(fake.p["LoopStatus"], "None")

    def test_controls(self):  # shown at once, before the player says so itself
        fake, me = self.start()
        for k in "z-r":
            me.adjust(k)
        _, p = me.snapshot()
        self.assertEqual((p["Shuffle"], p["Volume"], p["LoopStatus"]), (True, 0.95, "Playlist"))
        while not me.todo.empty():
            me.todo.get()()
        self.assertEqual(fake.p["Volume"], 0.95)
        player.time.now += 5
        fake.p["Shuffle"] = False  # changed elsewhere since
        self.assertFalse(me.snapshot()[1].get("Shuffle"))

    def test_shuffle_key_while_a_song_starts(self):  # keeping shuffle as it was must not undo the key
        fake, me = self.start()

        def sleep(secs):
            player.time.now += secs
            if fake.list == LIST and not me.shuffle:
                me.adjust("z")
                me.todo.get()()
                me.cur = player.pick()
                me.snapshot()

        self.patch(player.time, sleep=sleep)
        me.play(tid(3), LIST, SONGS)
        self.assertEqual((fake.song, fake.p["Shuffle"]), (tid(3), True))

    def test_clock(self):
        clock, t = player.Clock(), player.time.now
        p = dict(PlaybackStatus="Playing", Position=10_000_000, read_at=t - 2)
        self.assertEqual(clock.read(p, "a"), 12)
        self.assertEqual(clock.read({**p, "Position": 0, "read_at": t}, "a"), 12)  # a wrong 0 is ignored
        self.assertEqual(clock.read({**p, "Position": 0}, "b"), 2)
        self.assertEqual(clock.read(dict(PlaybackStatus="Paused", Position=7e6, read_at=t - 9), "b"), 7)

    def test_only_the_spotify_app_is_spotify(self):
        for name in ("spotify", "spotify.instance7"):
            self.assertTrue(player.is_spotify(name), name)
        for name in ("spotifyd", "spotify_player", None):
            self.assertFalse(player.is_spotify(name), name)


class MacTest(unittest.TestCase):
    def test_questions(self):  # what the bridge is asked
        with patch.object(mac.bridge, "ask") as ask:
            mac.put("spotify", "Shuffle", True)
            mac.do("spotify", "Seek", -5_000_000)
            mac.do("spotify", "SetPosition", "/x", 30_000_000)
            mac.do("spotify", "OpenUri", "spotify:track:a?context=spotify:album:b")
            mac.do("spotify", "OpenUri", "spotify:track:a")
            mac.do("music", "PlayPause")
        want = [
            dict(op="Shuffle", app="spotify", value=True),
            dict(op="Seek", app="spotify", secs=-5),
            dict(op="SetPosition", app="spotify", secs=30),
            dict(op="OpenUri", app="spotify", uri="spotify:track:a", context="spotify:album:b"),
            dict(op="OpenUri", app="spotify", uri="spotify:track:a", context=""),
            dict(op="PlayPause", app="music"),
        ]
        self.assertEqual([call.kwargs for call in ask.call_args_list], want)

    @unittest.skipUnless(common.MAC, "macOS only")
    def test_scripts_run(self):  # osascript takes both; a bad question is answered, not a crash
        bridge = mac.Bridge()
        self.addCleanup(lambda: bridge.proc and bridge.stop())
        self.assertIsInstance(bridge.ask(op="list"), list)
        self.assertIsNone(bridge.ask(op="nonsense", app="nobody"))
        self.assertIsInstance(bridge.ask(op="list"), list)
        script = mac.LISTEN % (1, json.dumps(mac.SIGNALS))  # its parent is not process 1: it stops at once
        subprocess.run(["osascript", "-l", "JavaScript", "-e", script], check=True, timeout=30)
