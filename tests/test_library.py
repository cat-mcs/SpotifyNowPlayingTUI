import json
import os
import sqlite3
from unittest.mock import patch

from nowplaying import common, library, search, spotify_db

from . import HOME, Case, FakeTime, never, spotify, tid


class ReaderTest(Case):
    def setUp(self):
        spotify.save_library()
        self.addCleanup(lambda: [os.unlink(f.path) for f in os.scandir(spotify.folder())])
        spotify.read()

    def query(self, sql, *args):
        db = sqlite3.connect(spotify_db.LIBRARY)
        self.addCleanup(db.close)
        return db.execute(sql, args).fetchall()

    def sidebar(self):
        return [json.loads(part) for part in self.query("SELECT * FROM sidebar")[0]]

    def test_songs(self):
        for n, *want in (
            (1, "Song 1", "Band", 1000, "none"),
            (4, "Song 4", "Band", 1000, tid(44)),
            (77, "Rare", "Band", 0, ""),  # known from the Liked Songs only
            (203, "Haze Jay", "Massive Attack, Sarah Jay", 1000, ""),
        ):
            (got,) = self.query("SELECT name, artist, ms, copy FROM tracks WHERE id = ?", tid(n))
            self.assertEqual([*got], want)

    def test_sidebar(self):
        rows, albums = self.sidebar()
        names = [(row["depth"], row["name"], len(row.get("ids", ""))) for row in rows]
        folder = [(0, "years", 0), (1, "2024", 2), (1, "old", 0), (2, "1999", 1)]
        self.assertEqual(names, [(0, "Liked Songs", 5), (0, "Mix", 9), *folder, (0, "Last", 0)])
        self.assertEqual(rows[0]["ids"], [tid(n) for n in (5, 1, 6, 8, 77)])  # the last added first
        got = [(a["name"], a["artist"], a["type"], a["ids"]) for a in albums]
        quiet, far = ("Quiet", "Band", "EP", [tid(5), tid(6), tid(7)]), ("Far", "Other", "album", [])
        self.assertEqual(got, [quiet, far])  # only the web knows the songs of the second

    def test_liked_songs_of_spotify_1_3(self):  # it keeps the old records, but no longer adds to them
        spotify.save("000002.log", spotify.log(9, spotify.likes((9, 300), (5, 203))))
        spotify.read()
        rows = self.sidebar()[0]
        self.assertEqual((len(rows), rows[0]["uri"], rows[0]["alias"]), (7, spotify.LIKED, spotify.LIKES))
        self.assertEqual(rows[0]["ids"], [tid(9), tid(5)])
        spotify.save("000003.log", spotify.log(20, spotify.liked(2, "Song 2", "Band", 400)))
        spotify.read()  # an older Spotify, which may have the new list from somewhere, but adds to its own
        self.assertEqual(self.sidebar()[0][0]["ids"], [tid(n) for n in (2, 5, 1, 6, 8, 77)])

    def test_newest_record_counts(self):
        gone = dict.fromkeys(spotify.album(spotify.QUIET, "", "", 0))
        new = spotify.playlist(spotify.MIX, "Mixed", 5), spotify.song(200, "Hello", "Beyoncé"), gone
        spotify.save("000002.ldb", spotify.table(5, spotify.playlist(spotify.MIX, "Older", 6)))
        spotify.save("000003.log", spotify.log(9, {k: v for part in new for k, v in part.items()}))
        spotify.read()
        rows, albums = self.sidebar()
        self.assertEqual((rows[1]["name"], rows[1]["ids"]), ("Mixed", [tid(5)]))
        self.assertEqual([a["name"] for a in albums], ["Far"])
        self.assertEqual(self.query("SELECT name FROM tracks WHERE id = ?", tid(200)), [("Hello",)])
        os.unlink(spotify.folder() + "/000003.log")  # and what a file said goes with it
        spotify.read()
        self.assertEqual(self.sidebar()[0][1]["name"], "Older")

    def test_damaged_records(self):
        mix = spotify.playlist(spotify.MIX, "Mix", 1)
        odd = spotify.log(9, dict.fromkeys(mix, b"\xff\xff"))
        for data in (spotify.table(9, mix)[:-60], odd, b"", b"x" * 99):
            spotify.save("000004.ldb", data)
            spotify.save("000005.log", data)
            spotify.read()
            self.assertEqual(len(self.sidebar()[0]), 7)

    def test_damaged_library(self):
        for junk in (b"junk" * 5000, b""):
            with open(spotify_db.LIBRARY, "wb") as f:
                f.write(junk)
            spotify.read()
            self.assertEqual(len(self.sidebar()[0]), 7)

    def test_many_files(self):  # shared out to several processes
        for n in range(20):
            spotify.save(f"1{n:05}.ldb", spotify.table(1, spotify.song(300 + n, "Extra", "Band")))
        spotify.read()
        self.assertEqual(self.query("SELECT count(*) FROM tracks WHERE name = 'Extra'"), [(20,)])

    def test_unsnappy(self):
        self.assertEqual(spotify_db.unsnappy(b"\x0a" + b"\x04ab" + bytes([2 | 7 << 2, 2, 0])), b"ab" * 5)

    def test_finds_every_spotify(self):
        flatpak, snap = "/.var/app/com.spotify.Client/cache/spotify", "/snap/spotify/common/.cache/spotify"
        for place in ("/.cache/spotify", flatpak, snap):
            home = HOME + "/" + place.split("/")[1]
            path = home + place + "/Users/me-user/primary.ldb"
            os.makedirs(path)
            with patch.dict(os.environ, HOME=home, XDG_CACHE_HOME=""), patch.object(spotify_db, "MAC", False):
                self.assertEqual(spotify_db.database(), path)


class LibraryTest(Case):
    def setUp(self):
        self.patch(search, background=never, LIBRARY="/nowhere")
        self.addCleanup(common.save_text, "tracks.json", "")
        self.patch(library, background=never, time=FakeTime())
        self.lib = library.Library()

    def state(self, name, data):
        path = os.path.join(HOME, name)
        with open(path, "wb") as f:
            f.write(data)
        return library.read_state(path)

    def test_state_files(self):  # what Spotify says it plays from
        record = spotify.record
        one, two = record((1, "spotify:track:" + tid(1))), record((3, spotify.gid(tid(2))))
        pages = (5, record((4, one))), (5, record((4, two), (4, record((1, "spotify:ad:x")))))
        about = record((1, "context_description"), (2, "Mix"))
        state = record((1, "spotify:search:a"), (3, about), *pages)
        for number in (1, 19, 1, 3, 3):
            state = record((number, state))
        want = "spotify:search:a", [tid(1), tid(2)], "Mix"
        self.assertEqual(self.state(library.CONTEXT, b"123\n" + state), want)
        self.assertIsNone(self.state(library.CONTEXT, b"123\n" + state[:-9]))
        state = record((1, "spotify:playlist:x"))
        self.assertEqual(self.state("list_player_mft_state", state), ("spotify:playlist:x", [], ""))
        self.assertEqual(
            self.state("list_player_play_request", record((1, state))), ("spotify:playlist:x", [], "")
        )

    def test_playing_liked_songs(self):  # Spotify 1.3 names the playlist it keeps them in
        lib, liked = self.lib, dict(name="Liked Songs", uri=spotify.LIKED, ids=[tid(1)], alias=spotify.LIKES)
        lib.links = {tid(1): ("", "")}
        self.patch(library, state_file=lambda: (1, "path"), read_state=lambda path: (spotify.LIKES, [], ""))
        lib.set_track(tid(1))
        lib.step()  # the library isn't there yet
        lib.local.rows, lib.local.lists = [liked], {spotify.LIKED: ("Liked Songs", [tid(1)])}
        lib.step()
        self.assertEqual((lib.ctx, lib.views[0]["name"]), (spotify.LIKED, "Liked Songs"))

    def test_page(self):
        lib, two = self.lib, dict(title="Two", isPlayable=False)
        songs = dict(title="One", subtitle="Band", duration=5000), two, dict(title="")
        data = dict(
            name="List", trackList=[dict(s, uri=f"spotify:track:{tid(n)}") for n, s in enumerate(songs, 1)]
        )
        for name in ("entity", "data", "state", "pageProps", "props"):
            data = {name: data}
        page = f'<script id="__NEXT_DATA__" type="x">{json.dumps(data)}</script>'.encode()
        with patch.object(library, "fetch", return_value=page):
            self.assertEqual(lib.listing("spotify:playlist:" + tid(9)), ("List", [tid(1), tid(2), tid(3)]))
        self.assertEqual((lib.song(tid(1))["ms"], lib.gone(tid(1)), lib.gone(tid(2))), (5000, False, True))
        self.assertIsNone(lib.song(tid(3)))  # to be looked up by itself: an empty title must not stick

    def test_page_out_of_reach(self):
        lib, uri = self.lib, "spotify:album:" + tid(9)
        lib.ask(uri)
        lib.step()
        self.assertIn(uri, lib.failed)
        lib.ask(uri)
        self.assertIsNone(lib.asked)  # not again at once
        library.time.now += 61
        lib.step()
        lib.ask(uri)
        self.assertEqual(lib.asked, uri)

    def test_started_list_shows_at_once(self):  # Spotify's file is late, and may name other lists on the way
        lib, uri, other = self.lib, "spotify:playlist:" + tid(9), "spotify:playlist:" + tid(8)
        lib.local.lists = {uri: ("Mine", [tid(1), tid(2)]), other: ("Other", [tid(3)])}
        lib.links = {tid(n): ("", "") for n in range(9)}
        self.patch(library, state_file=lambda: (1, "path"), read_state=lambda path: (other, [], ""))
        lib.set_track(tid(3))
        lib.step()
        self.assertEqual((lib.ctx, lib.views[0]["name"]), (other, "Other"))
        lib.set_track(tid(1))
        lib.started(uri)
        lib.step()
        self.assertEqual((lib.ctx, lib.views[0]["name"]), (uri, "Mine"))
        library.time.now += 9
        lib.step()
        self.assertEqual(lib.ctx, uri)  # the file still says what it said before
        lib.set_track(tid(3))
        lib.step()
        self.assertEqual(lib.ctx, other)  # but this song isn't in the list
