"""What Spotify is playing from (a playlist, album or artist) and the titles of its songs, without a login:
- Spotify's own files say which list it is, and some name its songs, in order (undocumented)
- the app's database, through spotify_db.py, has your library and the titles of most songs
- the public open.spotify.com pages have the rest
"""

import contextlib
import glob
import json
import os
import re
import threading
import time
import urllib.parse

from .common import background, clean, debug, fetch, load_text, save_text
from .protobuf import fields, get, track_id
from .search import Local, song
from .spotify_db import spotify_dirs

ID = r"[0-9A-Za-z]{22}"

# ---- Spotify's files (protobuf) ----
CONTEXT = "context_player_state_restore"
# Spotify 1.3 (macOS so far) has these instead, which name the list but not its songs: those come from your
# library or the public page, as for any list.
LIST_PLAYER = {"list_player_mft_state": (1,), "list_player_play_request": (1, 1)}


def state_file():  # -> (when it was written, path) of the newest
    found, folders = [], [f"{d}/Users/*/" for d in spotify_dirs()]
    for path in (path for f in folders for name in (CONTEXT, *LIST_PLAYER) for path in glob.glob(f + name)):
        with contextlib.suppress(OSError):
            found.append((os.stat(path).st_mtime_ns, path))
    return max(found, default=(None, None))


def read_state(path):  # -> (address of the list, ids of its songs, name), or None
    try:
        with open(path, "rb") as f:
            b = f.read()
        where = LIST_PLAYER.get(os.path.basename(path))
        if where:
            uri = get(b, *where).decode()
            return (uri, [], "") if re.match(r"spotify:[a-z-]+:", uri) else None
        context = fields(get(b[re.match(rb"\d+.", b, re.S).end() :], 3, 3, 1, 19, 1))
        uri = next(v for n, v in context if n == 1).decode()
        ids = []
        for item in (x for n, page in context if n == 5 for m, x in fields(page) if m == 4):
            address, gid = get(item, 1).decode(), get(item, 3)
            if re.fullmatch("spotify:track:" + ID, address):
                ids.append(address[-22:])
            elif len(gid) == 16:
                ids.append(track_id(gid))
        name = next((get(v, 2) for n, v in context if n == 3 and get(v, 1) == b"context_description"), b"")
        return (uri, ids, clean(name.decode(errors="replace"))) if uri else None  # none while it switches
    except (OSError, ValueError, StopIteration, IndexError, AttributeError, TypeError):
        return None


# ---- public pages ----
def entity(kind, id_):
    page = fetch(f"https://open.spotify.com/embed/{kind}/{id_}").decode(errors="replace")
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    return json.loads(m[1])["props"]["pageProps"]["state"]["data"]["entity"]


class Library:
    """Your library, the lists behind the current song, and what is known about songs. A thread does the
    looking up."""

    def __init__(self):
        self.version = 0  # goes up when there is something new to show
        self.local = Local(self.changed)
        self.own = {}  # id -> song(), from the web
        self.views = []  # dict(uri, kind, name, ids): what Spotify plays from, the song's album, its artist
        self.ctx = None  # address of the list that Spotify is playing from
        self.stamp = self.disk = None  # what its file says, see read_state()
        self.begun = None  # the list that was started here, what its file said then, and when
        self.track, self.since = None, time.monotonic()  # id of the current song, and since when it is on
        self.shown = None  # what the views were made for
        self.want = []  # ids on screen that still need a title
        self.asked = None  # a saved album on screen, of which the app doesn't know every song: its page does
        self.pages = {}  # address -> (when it was read, (name, ids))
        self.links = {}  # id of a song -> ids of its album and artist
        self.failed = {}  # what could not be looked up -> when. It is tried again after a minute
        self.blocked = set()  # songs that can't be played here, according to the web
        self.wake = threading.Event()
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            saved = json.loads(load_text("tracks.json"))
            self.own.update((i, song(i, *about)) for i, about in saved.items() if about[0])
        background(self.run)

    def changed(self):
        self.version += 1

    def song(self, tid):
        return self.local.songs.get(tid) or self.own.get(tid)

    def songs(self, uri):  # the ids of a list's songs, in order, as far as they are known
        view = next((v["ids"] for v in self.views if v["uri"] == uri), None)
        return self.local.lists.get(uri, ("", []))[1] or view or self.pages.get(uri, (0, ("", [])))[1][1]

    # ---- called by the pane ----
    def set_track(self, tid):
        if tid != self.track:
            self.track, self.since = tid, time.monotonic()
            self.wake.set()

    def started(self, uri):  # show it at once: Spotify and its file take some seconds
        self.begun = uri and (uri, self.disk, time.monotonic())
        self.since, self.shown = time.monotonic(), None
        if not self.songs(uri):
            self.publish([])
        self.wake.set()

    def need(self, ids):
        missing = [i for i in ids if not self.song(i)]
        if missing != self.want:
            self.want = missing
            self.wake.set()

    def ask(self, uri):
        if uri not in self.pages and uri not in self.failed:
            self.asked = uri
            self.wake.set()

    # ---- which songs Spotify can play, and under which id ----
    def copy(self, tid):
        return (self.local.songs.get(tid) or {}).get("copy", "")

    def gone(self, tid):
        return tid in self.blocked or self.copy(tid) == "none"

    def real(self, tid):  # the id Spotify really plays
        copy = self.copy(tid)
        return tid if copy in ("", "none") else copy

    def same(self, tid):  # it may report either
        return {tid, self.real(tid)}

    def where(self, tid, ids):  # position of a song in a list, under either id; or None
        if tid in ids:
            return ids.index(tid)
        real = self.real(tid)
        return next((at for at, i in enumerate(ids) if self.real(i) == real), None)

    def playable(self, tid):  # asks the web if the app doesn't know the song
        self.local.load([tid])
        if not self.local.songs.get(tid) and not self.gone(tid):
            self.attempt("whether it plays: " + tid, self.read_song, tid)
        return not self.gone(tid)

    # ---- looking things up ----
    def attempt(self, key, job, *args):  # -> what the job gives, or None if it fails, or did a moment ago
        if key in self.failed:
            return None
        try:
            return job(*args)
        except Exception:
            debug(f"looking up {key}")
            self.failed[key] = time.monotonic()
            return None

    def listing(self, uri):  # -> (name, ids) of an album, a playlist or an artist, or None
        mine = self.local.lists.get(uri)
        # a saved album of which the app doesn't know every song: its page says which of them can be played
        if mine and (uri not in self.local.saved or (mine[1] and all(map(self.local.songs.get, mine[1])))):
            return mine
        when, page = self.pages.get(uri, (-1e9, None))
        if time.monotonic() - when > 3600 and re.fullmatch(f"spotify:(album|playlist|artist):{ID}", uri):
            page = self.attempt(uri, self.read_page, uri) or page
        return page or mine

    def read_page(self, uri):
        e, ids = entity(*uri.split(":")[1:]), []
        for t in e.get("trackList") or []:
            if re.fullmatch("spotify:track:" + ID, t.get("uri") or ""):
                ids.append(t["uri"][-22:])
                self.learn(ids[-1], t.get("title"), t.get("subtitle"), t)
        self.pages[uri] = time.monotonic(), (clean(e.get("name")), ids)
        self.save()
        return self.pages[uri][1]

    def read_song(self, tid):
        e = entity("track", tid)
        self.learn(tid, e.get("name"), ", ".join(a["name"] for a in e.get("artists") or []), e)
        return True

    def learn(self, tid, name, artist, e):
        if clean(name):
            self.own[tid] = song(tid, clean(name), clean(artist), e.get("duration") or 0)
        (self.blocked.add if e.get("isPlayable") is False else self.blocked.discard)(tid)

    def save(self):
        newest = list(self.own.items())[-20000:]
        save_text("tracks.json", json.dumps({i: (s["name"], s["artist"], s["ms"]) for i, s in newest}))

    def links_of(self, tid):  # -> ids of its album and artist
        links = self.links.get(tid) or self.local.links(tid)
        links = links or self.attempt("links " + tid, self.read_links, tid)
        if links:
            self.links[tid] = links
        return links or ("", "")

    def read_links(self, tid):
        page = fetch("https://open.spotify.com/track/" + tid).decode(errors="replace")
        found = [re.search(rf'music:{what}" content="[^"]*/({ID})', page) for what in ("album", "musician")]
        return [m[1] if m else "" for m in found]

    # ---- the thread ----
    def run(self):
        while True:
            self.wake.wait(1)
            self.wake.clear()
            try:
                self.step()
            except Exception:
                debug("the library")  # undocumented formats can change: keep the pane alive

    def step(self):
        self.local.refresh(60)  # playlists changed in Spotify turn up by themselves
        uri, self.asked = self.asked, None
        if uri:
            self.listing(uri)
            self.changed()  # also if it failed: the pane says so
        again = [key for key, at in list(self.failed.items()) if time.monotonic() - at > 60]
        for key in again:
            del self.failed[key]
        ctx = self.context()
        self.ctx = ctx and ctx[0]
        late = time.monotonic() - self.since > 5
        now = self.track, self.ctx, self.stamp, late
        if self.track and (again or now != self.shown):
            self.shown = now
            self.refresh(self.track, ctx, late)
        self.titles()

    def context(self):  # -> (address, ids, name) of the list that Spotify is playing from, or None
        stamp, path = state_file()
        if stamp != self.stamp:
            self.stamp, self.disk = stamp, (path and read_state(path)) or self.disk
        for row in self.local.rows:
            if self.disk and self.disk[0] == row.get("alias"):  # Liked Songs, see spotify_db.likes()
                self.disk = row["uri"], [], ""
        begun, plain = self.begun, urllib.parse.unquote_plus
        if begun:
            uri, was, at = begun
            if not self.disk or plain(self.disk[0]) != plain(uri):
                # the file lags 3 s, may name other lists on the way, and before 1.3 never mentions Liked Songs
                name, ids = self.listing(uri) or ("", [])
                unchanged = self.disk == was and self.where(self.track, ids) is not None
                if unchanged or time.monotonic() - at < 8:
                    return uri, ids, name
            if self.begun is begun:
                self.begun = None
        return self.disk

    def publish(self, views):
        if views != self.views:
            self.views = views
            self.changed()

    def refresh(self, tid, ctx, late):
        views = []

        def add(uri, kind, name, ids):
            if ids and all(v["uri"] != uri for v in views):
                self.local.load(ids)
                views.append(dict(uri=uri, kind=kind, name=name, ids=ids))

        if ctx:
            uri, ids, name = ctx
            kind = next((k for k in ("album", "playlist", "artist", "search") if f":{k}:" in uri), "queue")
            if kind == "search":
                name = urllib.parse.unquote_plus(uri.split(":", 2)[2])
            elif uri.endswith(":collection"):
                kind, name = "playlist", "Liked Songs"
            listed = self.listing(uri) or ("", [])
            add(uri, kind, listed[0] or name or "Playing from", ids or listed[1])
        if views:
            self.publish(views[:])  # show this much before the slower look-ups
        for kind, id_ in zip(("album", "artist"), self.links_of(tid)):
            uri = f"spotify:{kind}:{id_}"
            add(uri, kind, *(self.listing(uri) or ("", [])))
        # what's playing isn't in the playlist (queued, or a stale file): lead with its album
        # (only once the song has been on for 5 s: the state file is slower than the song)
        if late and views and self.where(tid, views[0]["ids"]) is None:
            views.sort(key=lambda v: self.where(tid, v["ids"]) is None)
        self.publish(views)

    def titles(self):  # private or long playlists: those the app doesn't know, one by one
        self.local.load(self.want)
        looked = False
        for _ in range(40):  # then look at Spotify's file again
            tid = next((i for i in self.want if not self.song(i) and i not in self.failed), None)
            if not tid or self.wake.is_set():
                break
            if self.attempt(tid, self.read_song, tid):
                looked = True
                self.changed()
            time.sleep(0.1)
        if looked:
            self.save()
