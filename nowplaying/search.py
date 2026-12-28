"""Your library and every other song the Spotify app knows, as spotify_db.py saved them, and the search."""

import contextlib
import difflib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
from collections import Counter

from .common import background, bare, debug, fold
from .spotify_db import LIBRARY

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))  # the folder the package is in
SONG = "SELECT id, name, artist, ms, album, copy FROM tracks"  # what song() takes
# how much of an artist there is here, your own songs before all others
WEIGHT = """(SELECT count(*) + 5 * total(id IN mine) FROM tracks
            WHERE artist_id = artists.id AND copy != 'none')"""

# How well the text of a song, ' title | artists / album ', or of an album, ' title | artists ', fits what was
# typed: the first pattern that does counts.
SONGS = ("*| {} *", 100), (" {} |*", 98), ("*| {}*", 85), ("*|* {}*/*", 80), (" {}*", 75)
ALBUMS = (" {} |*", 100), (" {}*", 80), ("*| {}*", 70)


def song(id_, name, artist="", ms=0, album="", copy=""):  # copy: see spotify_db.track()
    return dict(kind="song", id=id_, name=name, artist=artist, ms=ms, album=album, copy=copy)


def section(label, rows):
    return [dict(kind="head", name=label), *rows] if rows else []


def rank(patterns, q, rest):
    cases = [f"WHEN text GLOB '{pattern.format(q)}' THEN {points}" for pattern, points in patterns]
    return f"CASE {' '.join(cases)} ELSE {rest} END"


def unique(rows):  # the same song is often known under several ids
    found = {}
    for row in rows:
        found.setdefault((fold(row["name"]) or row["name"], row.get("artist", "").split(",")[0]), row)
    return list(found.values())


@contextlib.contextmanager
def connect():
    address = pathlib.Path(LIBRARY).absolute().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(address, uri=True)) as db:
        db.execute("PRAGMA mmap_size = 268435456")  # a search reads most of the file: quicker without copying
        yield db


class Local:
    """Shows what was saved last time at once, then has it brought up to date, and again now and then."""

    def __init__(self, changed):
        self.changed = changed  # called when there may be something new to show
        self.rows = []  # the playlists tab: playlists and folders
        self.saved = {}  # the albums tab: address -> album
        self.lists = {}  # address -> (name, ids of its songs), for both
        self.songs = {}  # id -> song(), or None if the app doesn't know it: your own, and those asked for
        self.words = None  # see spell()
        self.state = "reading"
        self.taken = None  # when what is shown here was saved
        self.busy, self.looked = False, -1e9
        self.refresh()

    def refresh(self, every=10):  # at most once in so many seconds
        if not self.busy and time.monotonic() - self.looked >= every:
            self.busy = True
            background(self.work)

    def work(self):
        try:
            self.take()
            command, no = [sys.executable, "-m", "nowplaying.spotify_db"], subprocess.DEVNULL
            done = subprocess.run(command, cwd=ROOT, stdin=no, capture_output=True, timeout=600)
            if done.returncode:
                debug("reading the Spotify database: " + done.stderr.decode(errors="replace"))
            self.take()
        finally:
            self.state = "ready" if self.taken else "missing"
            self.busy, self.looked = False, time.monotonic()
            self.changed()

    def take(self):
        stamp = os.path.exists(LIBRARY) and os.stat(LIBRARY).st_mtime_ns
        got = stamp != self.taken and next(self.query("SELECT rows, albums FROM sidebar"), None)
        if not got:
            return
        rows, albums = map(json.loads, got)
        lists = {row["uri"]: (row["name"], row["ids"]) for row in rows + albums if "ids" in row}
        self.songs = self.look_up({i for _, ids in lists.values() for i in ids}.union(self.songs))
        self.lists, self.rows, self.saved = lists, rows, {album["uri"]: album for album in albums}
        self.taken, self.words = stamp, None
        self.changed()

    def query(self, sql, *args):
        with contextlib.suppress(sqlite3.Error), connect() as db:  # it may not be there yet, or be replaced
            yield from db.execute(sql, args)

    def look_up(self, ids):
        found = dict.fromkeys(ids)
        with contextlib.suppress(sqlite3.Error), connect() as db:
            for id_ in found:
                got = db.execute(SONG + " WHERE id = ?", (id_,)).fetchone()
                found[id_] = got and song(*got)
        return found

    def load(self, ids):  # have these in self.songs. It takes a moment, so not from the thread that draws
        self.songs.update(self.look_up([i for i in ids if i not in self.songs]))

    def links(self, id_):  # of a song: the ids of its album and artist
        return next(self.query("SELECT album, artist_id FROM tracks WHERE id = ?", id_), None)

    # ---- for the search on Spotify ----
    def artist_id(self, name):
        sql = f"SELECT id FROM artists WHERE text = ? ORDER BY {WEIGHT} DESC"
        return next((id_ for (id_,) in self.query(sql, f" {fold(name) or name} ")), None)

    def albums_by(self, artist_id):  # -> (id, name) of each
        plays = "EXISTS (SELECT * FROM tracks WHERE album = albums.id AND copy != 'none')"
        return self.query(f"SELECT id, name FROM albums WHERE artist_id = ? AND {plays}", artist_id)

    def same_songs(self, isrc, name, artist):  # -> songs, the very same recording first
        sql = f"""{SONG} WHERE copy != 'none' AND (isrc = ? OR (text GLOB ? OR text GLOB ?) AND
                  artist_id IN (SELECT id FROM artists WHERE text = ?)) ORDER BY isrc = ? DESC, heat DESC"""
        names = (f" {fold(n)} |*" for n in (name, bare(name)))
        return [song(*row) for row in self.query(sql, isrc or None, *names, f" {fold(artist)} ", isrc)]

    # ---- search ----
    def search(self, q):  # -> what find() gives, and the spelling if that had to be corrected
        q = fold(q)
        found = self.find(q)
        if q and not any(found.values()):
            better = self.spell(q)
            if better != q:
                return self.find(better), better
        return found, ""

    def find(self, q):  # q is from fold(): letters, digits and spaces, so it is safe to put into SQL
        words, tight = q.split(), q.replace(" ", "")
        if not words:
            return {}
        every = " AND ".join(f"instr(text, ' {word}')" for word in words)  # each starts a word of the text
        exact = f"text = ' {q} '" + f" OR replace(text, ' ', '') = '{tight}'" * (len(tight) > 3)
        artists = self.query(f"""
            SELECT id, name, ({exact}) AS exact FROM artists WHERE exact OR {every}
            ORDER BY exact DESC, 1000 * (text GLOB ' {q}*') + {WEIGHT} DESC LIMIT 20""")
        artists = [dict(kind="artist", id=i, name=name, exact=exact) for i, name, exact in artists]
        albums = self.query(f"""
            SELECT id, name, artist, {rank(ALBUMS, q, 50)} +
            (SELECT 15 * max(id IN mine) + 0.3 * max(heat) + min(count(*), 10) FROM tracks
             WHERE album = albums.id AND copy != 'none') AS score
            FROM albums WHERE {every} ORDER BY score DESC, id LIMIT 30""")
        albums = [dict(kind="album", id=i, name=name, artist=who) for i, name, who, score in albums if score]
        playlists = [r for r in self.rows if r["kind"] == "playlist"]
        playlists = [r for r in playlists if all(f" {word}" in " " + fold(r["name"]) for word in words)]
        return dict(
            artists=unique(artists)[: 1 if artists and artists[0]["exact"] else 4],
            albums=unique(albums)[:6],
            playlists=playlists[:5],
            songs=unique(self.find_songs(q, words, every, tight))[:300],
        )

    def find_songs(self, q, words, every, tight):
        named = " AND ".join(f"text GLOB '* {word}*/*'" for word in words)  # not only by the album's title
        score = rank(SONGS, q, f"CASE WHEN {named} THEN 70 ELSE 40 END")
        sql = SONG + " WHERE copy != 'none' AND {} ORDER BY {} DESC, id LIMIT 1000"
        rows = [*self.query(sql.format(every, score + " + 20 * (id IN mine) + 0.3 * heat"))]
        if not rows and len(tight) > 3:  # 'jayz', 'beachhouse': without the spaces
            close = f"replace(text, ' ', '') GLOB '*{tight}*/*'"
            rows = self.query(sql.format(close, "100 * (id IN mine) + heat"))
        return [song(*row) for row in rows]

    def spell(self, q):  # the nearest words that do occur
        if not self.words:
            texts = self.query("SELECT text FROM tracks WHERE copy != 'none'")
            self.words = Counter(word for (text,) in texts for word in text.split() if len(word) > 3)
        out = []
        for word in q.split():
            if len(word) > 3 and word not in self.words:
                like = [w for w in self.words if w[0] == word[0] and abs(len(w) - len(word)) < 3]
                near = lambda w: round(difflib.SequenceMatcher(None, word, w).ratio(), 1)
                close = difflib.get_close_matches(word, like, 4, 0.78)
                word = max(close, key=lambda w: (near(w), self.words[w]), default=word)
            out.append(word)
        return " ".join(out)
