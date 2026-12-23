"""Your library and every other song the Spotify app has stored, as saved by spotify_db.py; and the search over it."""

import difflib
import gc
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter

from .common import cache_path, debug, fold, norm

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))  # the folder the package is in


class Local:
    """Shows the last saved copy at once, then a fresh one; looks for changes now and then."""

    def __init__(self):
        self.rows = []  # the sidebar: playlists and folders
        self.saved = {}  # the albums tab: uri -> dict(name, artist, type, ids) of the albums you saved, newest first
        self.lists = {}  # playlist or saved album uri -> (name, track ids)
        self.names = {}  # track id -> [title, artists, ms]
        self.albums = {}  # track id -> album id
        self.isrc = {}  # recording code -> track ids
        self.by_name = {}  # (title, artist) -> track ids
        self.gone = set()  # tracks that can't be played here
        self.copies = {}  # track id -> the copy Spotify plays instead
        self.mine = set()  # tracks in your playlists and saved albums
        self.artists, self.releases, self.index = {}, {}, []  # for the search, see take_tracks()
        self.version = 0
        self.state = "reading"
        self.read = -1e9
        self.busy = False
        self.taken = self.tag = None
        self.named = False  # the first look at the saved copy is over: its titles are in, if there was one
        self.words = None
        self.refresh()

    def refresh(self, every=10):  # at most every so many seconds
        if self.busy or time.monotonic() - self.read < every:
            return
        self.busy = True
        threading.Thread(target=self.work, daemon=True).start()

    def work(self):
        was = self.state
        try:
            if not self.version:
                self.take()
            self.named = True
            done = subprocess.run(
                [sys.executable, "-m", "nowplaying.spotify_db"],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=120,
            )
            if done.returncode:
                debug("reading the Spotify database: " + done.stderr.decode(errors="replace").strip())
            self.take()
        except Exception:
            debug("the library")
        finally:
            self.state = "ready" if self.version else "missing"
            self.read = time.monotonic()
            self.busy = False
            if self.state != was:
                self.version += 1

    def take(self):  # read in small pieces, so the picture never stutters
        collecting = gc.isenabled()
        gc.disable()  # a million new objects and not one cycle among them: no use looking for any
        try:
            self.take_now()
        finally:
            if collecting:
                gc.enable()

    def take_now(self):
        try:
            stamp = os.stat(cache_path("library.jsonl")).st_mtime_ns
            if stamp == self.taken:
                return
            with open(cache_path("library.jsonl")) as f:
                head = json.loads(f.readline())
                rows, saved = head["rows"], {a["uri"]: a for a in head.get("albums", ())}
                mine = {i for row in rows + list(saved.values()) for i in row.get("ids", ())}
                # the playlists and albums at once, a big library's titles and search a few seconds later
                self.lists = {r["uri"]: (r["name"], r["ids"]) for r in rows if r["kind"] == "playlist"}
                self.lists.update((u, (a["name"], a["ids"])) for u, a in saved.items() if a["ids"])
                self.rows, self.saved, self.mine = rows, saved, mine
                self.version += 1
                tracks = {}
                if head["tag"] != self.tag:
                    for line in f:
                        tracks.update(json.loads(line))
                        time.sleep(0.001)
        except (OSError, ValueError, KeyError):
            return
        if tracks:
            self.names.update((i, t[:3]) for i, t in tracks.items())  # the titles, then the search
            self.version += 1
            self.take_tracks(tracks, mine)
        self.taken, self.tag = stamp, head["tag"]
        self.version += 1

    def take_tracks(self, tracks, mine):  # t: see spotify_db.track()
        names, albums, isrc, by_name, gone, copies, index = {}, {}, {}, {}, set(), {}, []
        artists, releases, votes = {}, {}, {}
        folded, normed = {}, {}  # artists come back track after track: each name worked out once

        def folding(name):
            f = folded.get(name)
            if f is None:
                f = folded[name] = fold(name)
            return f

        def vote(name, id_, n):
            key = folding(name) or name
            c = votes.get(key)
            if c is None:
                c = votes[key] = Counter()
            c[id_, name] += n

        for n, (i, t) in enumerate(tracks.items()):
            if n % 500 == 0:
                time.sleep(0.001)
            title, who, ms, album, album_name, code, first, first_id, copy, heat, text, others = t
            names[i] = t[:3]
            if album:
                albums[i] = album
            if copy == "none":
                gone.add(i)
                continue  # never offered by the search
            if copy:
                copies[i] = copy
            if code:
                isrc.setdefault(code, []).append(i)
            nf = normed.get(first)
            if nf is None:
                nf = normed[first] = norm(first)
            by_name.setdefault((norm(title), nf), []).append(i)
            index.append((text, heat, i))
            if first_id:
                vote(first, first_id, 1 + 5 * (i in mine))
            for name, id_ in others.items():
                vote(name, id_, 0.1)
            if album:
                r = releases.get(album)
                if not r:
                    r = releases[album] = dict(
                        id=album,
                        name=album_name,
                        artist=first,
                        by={first_id},
                        n=0,
                        mine=0,
                        heat=0,
                        text=" %s | %s " % (text.split("|")[2].strip(), folding(first)),
                    )
                r["n"] += 1
                r["mine"] += i in mine
                r["heat"] = max(r["heat"], heat)
                r["by"].add(first_id)
                if len(r["by"]) > 2:
                    r["artist"] = "various artists"
        for key, c in votes.items():
            (id_, name), n = c.most_common(1)[0]
            artists[key] = dict(id=id_, name=name, weight=sum(c.values()))
        self.names.update(names)
        self.albums, self.isrc, self.by_name, self.gone, self.copies = albums, isrc, by_name, gone, copies
        self.artists, self.releases, self.index, self.words = artists, releases, index, None

    # ---- search ----
    def search(self, q):  # -> dict(artists, albums, lists, songs = ids, fixed = corrected spelling or '')
        out = self.find(fold(q))
        out["fixed"] = ""
        if not any(out[k] for k in ("artists", "albums", "lists", "songs")):
            better = self.spell(fold(q))
            if better != fold(q):
                out = self.find(better)
                out["fixed"] = better
        return out

    def find(self, q):
        words = [" " + w for w in q.split()]
        phrase = " " + q
        whole = phrase + " "
        if not words:
            return dict(artists=[], albums=[], lists=[], songs=[])

        def hit(text):
            return all(w in text for w in words)  # every word typed starts a word of the text

        songs = []
        mine = self.mine
        for text, heat, i in self.index:
            for w in words:
                if w not in text:
                    break
            else:
                title, who, _ = text.split("|")
                score = (
                    100
                    if who.startswith(whole)
                    else 98
                    if title == whole
                    else 85
                    if who.startswith(phrase)
                    else 80
                    if phrase in who
                    else 75
                    if title.startswith(phrase)
                    else 70
                    if hit(title + who)
                    else 40
                )
                songs.append((-score - (20 if i in mine else 0) - heat * 0.3, i))
        if not songs and len(q) > 3:  # 'jayz', 'beachhouse': without the spaces
            tight = q.replace(" ", "")
            for text, heat, i in self.index:
                t = text.replace(" ", "")
                if tight in t and any(tight in part for part in t.split("|")[:2]):
                    songs.append((-heat - 100 * (i in mine), i))
        songs.sort()
        seen, ids = set(), []
        for _, i in songs:  # the same song is often known under several ids
            t = self.names[i]
            key = fold(t[0]) or t[0], t[1].split(",")[0]
            if key not in seen:
                seen.add(key)
                ids.append(i)
                if len(ids) == 300:
                    break
        tight = q.replace(" ", "")
        people = []
        for k, a in self.artists.items():
            t, every = " " + k, True
            for w in words:
                if w not in t:
                    every = False
                    break
            if every or (len(tight) > 3 and k.replace(" ", "") == tight):
                score = (k == q or k.replace(" ", "") == tight) * 10**6 + k.startswith(q) * 1000 + a["weight"]
                people.append((score, a["name"], a))
        people.sort(key=lambda p: -p[0])
        exact = people and people[0][0] >= 10**6
        discs = []
        for r in self.releases.values():
            t = r["text"]
            for w in words:
                if w not in t:
                    break
            else:
                name, who = t.split("|")
                score = (
                    100
                    if name == whole
                    else 80
                    if name.startswith(phrase)
                    else 70
                    if who.startswith(phrase)
                    else 50
                )
                discs.append(
                    (-score - (15 if r["mine"] else 0) - r["heat"] * 0.3 - min(r["n"], 10), r["id"], r)
                )
        discs.sort(key=lambda d: d[:2])
        seen, albums = set(), []
        for *_, r in discs:
            if (key := (fold(r["name"]), r["artist"])) not in seen:
                seen.add(key)
                albums.append(r)
            if len(albums) == 6:
                break
        lists = [row for row in self.rows if row["kind"] == "playlist" and hit(" " + fold(row["name"]))]
        return dict(
            artists=[a for *_, a in people[: 1 if exact else 4]], albums=albums, lists=lists[:5], songs=ids
        )

    def spell(self, q):  # nearest words that do occur
        if self.words is None:
            self.words = Counter(w for text, *_ in self.index for w in text.split() if len(w) > 3)
        out = []
        for w in q.split():
            if len(w) > 3 and w not in self.words:
                near = [v for v in self.words if v[0] == w[0] and abs(len(v) - len(w)) < 3]
                got = difflib.get_close_matches(w, near, 4, 0.78)
                if got:
                    w = max(
                        got,
                        key=lambda g: (round(difflib.SequenceMatcher(None, w, g).ratio(), 1), self.words[g]),
                    )
            out.append(w)
        return " ".join(out)
