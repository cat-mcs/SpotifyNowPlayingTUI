"""Track-list pane for nowplaying: what Spotify is playing from (playlist / album / artist), pick a song to play.
No login or API key. Sources:
  - Spotify's own context_player_state_restore file: the context URI and its track ids, in order (undocumented)
  - the app's local database, through spotify_db.py: your playlists and folders, Liked Songs, saved albums, titles of
    known tracks
  - the public open.spotify.com pages: titles, lengths, the album and artist of a track
"""

import glob
import json
import os
import re
import threading
import time
import urllib.parse
from collections import ChainMap

from .common import cell, clean, debug, fetch, fit, load_text, mmss, save_text, spotify_dirs, width
from .online import Web
from .player import alone
from .protobuf import fields, sub, track_id
from .search import Local
from .upnext import UpNext

ID = r"[0-9A-Za-z]{22}"


def to(x):
    return "\x1b[%dG" % x  # cursor to this column: keeps columns straight whatever a title does


# ---- Spotify's state file (protobuf) ----
def read_context(path):  # -> (uri, [track ids], name or '') or None
    try:
        with open(path, "rb") as f:
            b = f.read()
        ctx = fields(sub(b[re.match(rb"\d+.", b, re.S).end() :], 3, 3, 1, 19, 1))
        uri = next(v for n, v in ctx if n == 1).decode()
        if not uri:
            return None  # seen for a moment while Spotify switches
        meta, ids = {}, []
        for n, v in ctx:
            if n == 3:
                d = dict(fields(v))
                meta[d.get(1, b"")] = d.get(2, b"")
            elif n == 5:  # a page of tracks
                for m, t in fields(v):
                    if m != 4:
                        continue
                    d = dict(fields(t))
                    uri_, gid = d.get(1, b"").decode(), d.get(3, b"")
                    if re.fullmatch("spotify:track:" + ID, uri_):
                        ids.append(uri_[-22:])
                    elif len(gid) == 16:
                        ids.append(track_id(gid))
        return uri, ids, clean(meta.get(b"context_description", b"").decode(errors="replace"))
    except (OSError, ValueError, StopIteration, IndexError, AttributeError, TypeError):
        return None


# Spotify 1.3 (macOS so far) keeps it in list_player_* files instead, which name the list but not its songs:
# those come from your library or the public page, as for any list.
STATE_FILES = "context_player_state_restore", "list_player_mft_state", "list_player_play_request"


def read_list_player(path):  # -> (uri, [], '') or None
    try:
        with open(path, "rb") as f:
            b = f.read()
        top = next(v for n, v in fields(b) if n == 1)
        if path.endswith("play_request"):
            top = next(v for n, v in fields(top) if n == 1)
        uri = top.decode()
        return (uri, [], "") if re.match(r"spotify:[a-z-]+:", uri) else None
    except (OSError, ValueError, StopIteration, IndexError, AttributeError, TypeError, UnicodeDecodeError):
        return None


def state_file():  # the newest of Spotify's files that say what it plays from
    files = [f for p in spotify_dirs() for name in STATE_FILES for f in glob.glob(p + "/Users/*/" + name)]
    stamped = []
    for f in files:
        try:
            stamped.append((os.stat(f).st_mtime_ns, f))
        except OSError:
            pass
    return max(stamped) if stamped else (None, None)


def read_state(path):
    return read_context(path) if path.endswith("context_player_state_restore") else read_list_player(path)


# ---- public pages ----
def get(url):
    return fetch(url).decode(errors="replace")


def entity(kind, id_):
    m = re.search(
        r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', get(f"https://open.spotify.com/embed/{kind}/{id_}"), re.S
    )
    return json.loads(m[1])["props"]["pageProps"]["state"]["data"]["entity"]


PLAYING = {True: "󰐊", False: "󰏤"}  # the icon beside the current song
TABS = "playlists", "albums"  # of the left column


class Library:
    """Background worker. `views` is what the pane can show; `names` maps track id -> [title, artist, ms]."""

    def __init__(self):
        self.local = Local()
        self.own = {}  # own: titles looked up on the web
        self.views, self.names, self.version = [], ChainMap(self.own, self.local.names), 0
        self.ctx = None  # uri Spotify is playing from
        self.hint = self.disk = None  # hint: what we just started, disk: what the state file says
        self.expect = None  # an album being loaded
        self.note = ""
        self.since = time.monotonic()  # the last song change
        self.track = None  # id of the current song
        self.want = []  # ids on screen that still need a title
        self.asked = None  # a saved album on screen whose titles we lack: its page has them all
        self.lists, self.links, self.failed = {}, {}, {}
        self.wake = threading.Event()
        self.blocked = set()  # like local.gone, but learned from the web
        self.saving = threading.Lock()
        try:
            self.own.update(json.loads(load_text("tracks.json")))
        except ValueError:
            pass
        threading.Thread(target=self.run, daemon=True).start()

    def set_track(self, tid):
        if tid != self.track:
            self.track = tid
            self.since = time.monotonic()
            self.wake.set()

    def started(self, uri):  # the state file lags 3 s, and never mentions Liked Songs
        got = self.local.lists.get(uri)
        self.hint = got and (uri, got[1], got[0], self.disk, time.monotonic())
        self.expect = None if got or not uri else (urllib.parse.unquote_plus(uri), time.monotonic())
        self.note = "Loading…"
        self.wake.set()

    def need(self, ids):
        ids = [i for i in ids if i not in self.names]
        if ids != self.want:
            self.want = ids
            if ids:
                self.wake.set()

    def attempt(self, key, fn):  # run fn unless it failed in the last minute
        if time.monotonic() - self.failed.get(key, -1e9) < 60:
            return None
        try:
            return fn()
        except Exception:
            debug("looking up " + str(key))
            self.failed[key] = time.monotonic()
            return None

    def ask(self, uri):  # look a saved album up on the web, without waiting for it
        if uri not in self.lists and time.monotonic() - self.failed.get(uri, -1e9) >= 60:
            self.asked = uri
            self.wake.set()

    def listing(self, uri):  # (name, ids) of an album / playlist / artist
        mine = self.local.lists.get(uri)
        # but a saved album whose titles we lack goes to its page: one look instead of one for each song
        if mine and (uri not in self.local.saved or all(i in self.names for i in mine[1])):
            return mine
        hit = self.lists.get(uri)
        if hit and time.monotonic() - hit[0] < 3600:
            return hit[1]
        m = re.fullmatch(rf"spotify:(album|playlist|artist):({ID})", uri)
        if not m:
            return None

        def fetch():
            e = entity(m[1], m[2])
            ids = []
            for t in e.get("trackList") or []:
                if not re.fullmatch("spotify:track:" + ID, t.get("uri") or ""):
                    continue
                ids.append(t["uri"][-22:])
                self.names[ids[-1]] = [
                    clean(t.get("title")),
                    clean(t.get("subtitle")),
                    t.get("duration") or 0,
                ]
                self.note_playable(ids[-1], t)
            self.lists[uri] = (time.monotonic(), (clean(e.get("name")), ids))
            self.save()
            return self.lists[uri][1]

        return self.attempt(uri, fetch) or (hit[1] if hit else mine)

    def links_of(self, tid):  # (album uri, artist uri)
        if tid not in self.links:

            def fetch():
                h = get("https://open.spotify.com/track/" + tid)
                al = re.search(rf'music:album" content="[^"]*album/({ID})', h)
                ar = re.search(rf'music:musician" content="[^"]*artist/({ID})', h)
                return (al and "spotify:album:" + al[1], ar and "spotify:artist:" + ar[1])

            got = self.attempt("links" + tid, fetch)
            if not got:
                return None, None
            self.links[tid] = got
        return self.links[tid]

    def save(self):  # one at a time: several lookups may finish together
        with self.saving:
            self.save_now()

    def save_now(self):
        try:
            save_text("tracks.json", json.dumps(dict(list(self.own.items())[-20000:])))
        except RuntimeError:
            pass  # changed meanwhile; the next save has it

    # ---- which songs Spotify can play ----
    def gone(self, tid):
        return tid in self.local.gone or tid in self.blocked

    def real(self, tid):
        return self.local.copies.get(tid, tid)  # the id Spotify really plays

    def same(self, tid):
        return {tid, self.real(tid)}  # it may report either

    def where(self, tid, ids):  # position of a song in a list, under either id; or None
        if tid in ids:
            return ids.index(tid)
        real = self.real(tid)
        return next((i for i, t in enumerate(ids) if self.real(t) == real), None)

    def note_playable(self, tid, e):
        if e.get("isPlayable") is False:
            self.blocked.add(tid)
        else:
            self.blocked.discard(tid)

    def playable(self, tid):  # asks the web if the app's database doesn't know the song
        if not self.gone(tid) and tid not in self.local.names:

            def ask():
                self.note_playable(tid, entity("track", tid))
                return True

            self.attempt("play" + tid, ask)
        return not self.gone(tid)

    def publish(self, views):
        if views != self.views:
            self.views = views
        self.version += 1

    def run(self):
        seen = disk = last = None
        while True:
            self.wake.wait(1)
            self.wake.clear()
            try:
                self.local.refresh(60)  # playlists changed in Spotify turn up by themselves
                uri, self.asked = self.asked, None
                if uri and self.listing(uri):
                    self.version += 1
                stamp, path = state_file()
                if stamp != seen:
                    seen = stamp
                    disk = (path and read_state(path)) or disk
                tid = self.track
                ctx = disk
                self.disk = disk and disk[0]
                hint = self.hint
                if hint:  # trust it until the file changes or another list's song plays
                    if self.disk == hint[3] and (
                        self.where(tid, hint[1]) is not None or time.monotonic() - hint[4] < 5
                    ):
                        ctx = hint[:3]
                    elif self.hint is hint:
                        self.hint = None
                if self.expect:  # show nothing rather than whatever Spotify passes through
                    uri, at = self.expect
                    if not (disk and urllib.parse.unquote_plus(disk[0]) == uri) and time.monotonic() - at < 8:
                        if self.views:
                            self.publish([])
                        last = None
                        self.ctx = None
                        continue
                    self.expect = None
                self.ctx = ctx and ctx[0]
                late = time.monotonic() - self.since > 5
                if not tid:
                    continue
                key = (tid, ctx and ctx[0], seen, late)
                if key != last or any(time.monotonic() - t > 60 for t in self.failed.values()):
                    self.failed = {k: t for k, t in self.failed.items() if time.monotonic() - t < 60}
                    self.refresh(tid, ctx, late)
                    last = key
                self.titles()
            except Exception:
                debug("the library")  # undocumented formats can change: keep the pane alive

    def refresh(self, tid, ctx, late=True):
        views = []
        if ctx:
            uri, ids, name = ctx
            got = self.listing(uri)
            kind = next((k for k in ("album", "playlist", "artist") if f":{k}:" in uri), None)
            if uri.endswith(":collection"):
                kind, name = "playlist", "Liked Songs"
            if uri.startswith("spotify:search:"):
                kind, name = "search", urllib.parse.unquote_plus(uri[15:])
            ids = ids or (got[1] if got else [])
            if ids:
                views.append(
                    dict(
                        uri=uri,
                        kind=kind or "queue",
                        name=(got and got[0]) or name or "Playing from",
                        ids=ids,
                    )
                )
        if views:
            self.publish(list(views))  # show this much before the slower lookups
        album, artist = self.links_of(tid)
        for uri, kind in ((album, "album"), (artist, "artist")):
            if not uri or any(v["uri"] == uri for v in views):
                continue
            got = self.listing(uri)
            if got and got[1]:
                views.append(dict(uri=uri, kind=kind, name=got[0], ids=got[1]))
        # what's playing isn't in the playlist (queued, or a stale file): lead with its album
        # (only once the song has been on for 5 s: the state file is slower than the song)
        if late and views and self.where(tid, views[0]["ids"]) is None:
            views.sort(key=lambda v: self.where(tid, v["ids"]) is None)
        self.publish(views)

    def titles(self):  # private or long playlists: look titles up one by one
        if not self.local.named:  # the app's database may have them: wait for its saved copy
            return
        n = 0
        while self.want and n < 40:
            i = next(
                (
                    i
                    for i in self.want
                    if i not in self.names and time.monotonic() - self.failed.get(i, -1e9) >= 60
                ),
                None,
            )
            if i is None:
                break

            def fetch():
                e = entity("track", i)
                self.note_playable(i, e)
                return [
                    clean(e.get("name")),
                    clean(", ".join(a["name"] for a in e.get("artists") or [])),
                    e.get("duration") or 0,
                ]

            got = self.attempt(i, fetch)
            n += 1
            if got:
                self.names[i] = got
                self.version += 1
            time.sleep(0.1)
        if n:
            self.save()


# ---- the pane ----
class Pane:
    """Two columns: your library on the left, songs on the right. Too narrow for both: the one in use.
    mode (right column): 'now' = what's playing, 'open' = the playlist picked on the left, 'search'."""

    SPLIT = 66  # columns needed to show both

    def __init__(self, play):
        self.lib = Library()
        self.local = self.lib.local

        def begin(tid, uri, following):
            first = None
            if not tid:  # a whole list: its first song, for when shuffle is off
                first = next((i for i in self.songs(uri) if not self.lib.gone(i)), None)
                if alone(uri) and not self.queue.shuffle:
                    tid = first
            elif self.lib.gone(tid):
                self.refused(tid)
                return
            if tid and alone(uri):
                self.queue.follow(uri, self.songs(uri), tid)
            here = uri is None or uri == self.lib.ctx
            self.lib.started(uri)
            play(tid, uri, following, first, here)

        self.queue = UpNext(begin, self.lib)
        self.play = begin  # (track id or None, context uri, it is simply the next track)
        self.uri = None  # 'now' view chosen with a (playlist/album/artist); None = whatever leads
        self.mode = "now"
        self.opened = None  # opened: uri of the playlist in the right column
        self.focus = "main"
        self.tab = load_text("tab") if load_text("tab") in TABS else TABS[0]
        self.typing = None  # typing: None, 'main' / 'side' (filters) or 'search'
        self.sel = self.top = 0
        self.touched = 0.0
        self.places = {}
        self.ssel = self.stop = 0
        self.sides = []
        self.smade = None
        self.filter = self.sfilter = self.query = ""
        self.cur = self.title = None
        self.rows = []
        self.h = 1
        self.sw = 0
        self.found = []  # the search's rows, and the (query, library version) they were made for
        self.made = None
        self.hunt = None  # wakes the thread that searches
        self.cache = {}
        self.web = Web(self.lib)
        self.trail = []  # online pages opened from search: [page, title, sel, top]
        self.notice = ("", 0.0)  # a message for the last line
        try:
            self.closed = set(json.loads(load_text("closed.json")))  # folders folded shut, by path
        except (ValueError, TypeError):
            self.closed = set()

    def songs(self, uri):  # the ids of a list's songs, in order, if they are known here
        page = self.trail[-1][0] if self.trail else {}
        return (
            self.local.lists.get(uri, ("", ()))[1]
            or next((v["ids"] for v in self.lib.views if v["uri"] == uri), ())
            or ([r["tid"] for r in page["rows"] if r.get("tid")] if uri and page.get("uri") == uri else ())
            or self.lib.lists.get(uri, (0, ("", ())))[1][1]
        )

    def refused(self, tid):  # Spotify would skip about, or reload the list on another song
        self.notice = (
            "“%s” is not available on Spotify in your country" % self.lib.names.get(tid, ["This song"])[0],
            time.monotonic() + 6,
        )
        if self.lib.note == "Loading…":
            self.lib.note = ""

    # ---- right column ----
    def view(self):
        if self.mode == "queue":
            return dict(uri=None, kind="playlist", name="queue", ids=[e["tid"] for e in self.queue.items])
        if self.mode == "open":
            a = self.local.saved.get(self.opened)
            if a:  # its songs from the app's database, or else from its page
                hit = self.lib.lists.get(self.opened)
                ids = a["ids"] or (hit[1][1] if hit else [])
                if not hit and (not ids or any(i not in self.lib.names for i in ids)):
                    self.lib.ask(self.opened)
                return dict(uri=self.opened, kind="album", name=a["name"], ids=ids, label=a["type"])
            name, ids = self.local.lists.get(self.opened, ("", []))
            return dict(uri=self.opened, kind="playlist", name=name, ids=ids)
        vs = self.lib.views
        return next((v for v in vs if v["uri"] == self.uri), vs[0] if vs else None)

    def playing(self, tid):
        return self.cur is not None and self.lib.real(tid) == self.lib.real(self.cur)

    def visible(self, v):
        if not self.filter:
            return range(len(v["ids"]))
        q = self.filter.casefold()
        return [
            i for i, t in enumerate(v["ids"]) if q in " ".join(self.lib.names.get(t, ["", ""])[:2]).casefold()
        ]

    def playing_row(self, v):
        if self.mode == "queue" or (self.mode == "open" and v["uri"] != self.lib.ctx):
            return None
        at = self.lib.where(self.cur, v["ids"])
        if at is not None:
            return at
        # Spotify may play another copy of the same song, under a different id
        return next(
            (
                i
                for i, t in enumerate(v["ids"])
                if self.title and self.lib.names.get(t, [None])[0] == self.title
            ),
            None,
        )

    def results(self):  # rows of the search screen: those of the last search that finished
        if self.trail:
            return self.trail[-1][0]["rows"]
        if (self.query, self.local.version) != self.made:
            # a big library takes up to a second to search: a thread does it, the screen keeps moving
            if not self.hunt:
                self.hunt = threading.Event()
                threading.Thread(target=self.hunting, daemon=True).start()
            self.hunt.set()
        return self.found

    def hunting(self):  # searches for the newest query, until no newer one has been typed
        while True:
            self.hunt.wait()
            self.hunt.clear()
            key = (self.query, self.local.version)
            if key == self.made:
                continue
            try:
                self.found, self.made = self.search(key[0].strip()), key
            except Exception:
                debug("search")
                self.made = key

    def search(self, q):
        got = self.local.search(q)
        found = [dict(kind="online", name="Search all of Spotify for “%s”" % q)] if q else []
        if got["fixed"]:
            found.append(dict(kind="head", name="showing “%s”" % got["fixed"]))
        for label, rows in (
            ("artists", [dict(a, kind="artist", info="") for a in got["artists"]]),
            ("albums", [dict(r, kind="album", year="") for r in got["albums"]]),
            ("playlists", [dict(e, depth=0) for e in got["lists"]]),
            ("songs", [dict(kind="track", id=i) for i in got["songs"]]),
        ):
            if rows:
                found += [dict(kind="head", name=label)] + rows
        return found

    def track(self, tid, title):
        if tid == self.cur:
            return
        self.cur, self.title = tid, title
        self.lib.set_track(tid)

    def idle(self):
        return (
            self.mode == "now"
            and not self.typing
            and not self.filter
            and time.monotonic() - self.touched > 15
        )

    def show(self, mode, opened=None):  # change the right column, remembering the place in each list
        if (mode, opened) == (self.mode, self.opened):
            return
        self.places[self.mode, self.opened] = self.sel, self.top
        self.mode, self.opened, self.filter = mode, opened, ""
        at = self.places.get((mode, opened))
        if at is None:
            n = self.playing_row(self.view()) if mode == "open" else None
            at = (n or 0, (n or 0) - self.h // 2)
        self.sel, self.top = at
        self.touched = 0.0 if mode == "now" else time.monotonic()

    # ---- left column ----
    def side(self):
        key = (self.sfilter, self.local.version, len(self.queue.items), len(self.closed), self.tab)
        if key != self.smade:
            was = self.sides[self.ssel] if self.smade and self.ssel < len(self.sides) else None
            q = self.sfilter.casefold()
            albums = list(self.local.saved.values()) if self.tab == "albums" else None
            if q and albums is not None:
                self.sides = [a for a in albums if q in (a["name"] + " " + a["artist"]).casefold()]
            elif q:
                self.sides = [
                    e for e in self.local.rows if e["kind"] == "playlist" and q in e["name"].casefold()
                ]
            else:
                self.sides = [
                    dict(kind="now", name="Playing now"),
                    dict(kind="search", name="Search"),
                ] + (albums if albums is not None else self.tree())
                if key[2]:
                    self.sides.insert(1, dict(kind="queue", name="Queue  %d" % key[2]))
            self.smade = key
            if q:
                self.ssel = self.stop = 0
            elif was and was["kind"] == "folder":
                self.select(was["path"])  # stay put while the library refreshes
            else:
                self.point()
            self.ssel = max(0, min(self.ssel, len(self.sides) - 1))
        return self.sides

    def tree(self):  # the rows of your library, without what's in closed folders
        out, path = [], []
        for row in self.local.rows:
            del path[row["depth"] :]
            inside = "/".join(path)
            hidden = any("/".join(path[:n]) in self.closed for n in range(1, len(path) + 1))
            row = dict(row, folder=inside)
            if row["kind"] == "folder":
                path.append(row["name"].replace("/", " "))
                row.update(path="/".join(path), closed="/".join(path) in self.closed, uris=[])
            else:
                for f in out:
                    if f["kind"] == "folder" and (inside + "/").startswith(f["path"] + "/"):
                        f["uris"].append(row["uri"])
            if not hidden:
                out.append(row)
        return out

    def select(self, path):  # a folder on the left
        self.ssel = next((i for i, e in enumerate(self.sides) if e.get("path") == path), self.ssel)

    def fold(self, e, shut):
        (self.closed.add if shut else self.closed.discard)(e["path"])
        save_text("closed.json", json.dumps(sorted(self.closed)))
        self.select(e["path"])
        self.side()

    def point(self):  # select the row on the left that the right column shows
        rows = self.side()
        at = next(
            (
                i
                for i, e in enumerate(rows)
                if e["kind"] == self.mode or (self.mode == "open" and e.get("uri") == self.opened)
            ),
            None,
        )
        if at is None and self.mode == "open":  # in a closed folder: select that
            at = next(
                (
                    i
                    for i, e in enumerate(rows)
                    if e["kind"] == "folder" and e["closed"] and self.opened in e["uris"]
                ),
                None,
            )
        if at is not None:
            self.ssel = at

    def apply(self):  # the other way round
        rows = self.side()
        if not rows:
            return
        e = rows[self.ssel]
        if e["kind"] in ("playlist", "album"):
            self.show("open", e["uri"])
        elif e["kind"] != "folder":
            self.show(e["kind"])

    def in_tab(self, uri):  # is this list in the tab on show
        return (uri in self.local.saved) == (self.tab == "albums")

    def set_tab(self, tab):
        if tab == self.tab:
            return
        self.tab = tab
        save_text("tab", tab)
        self.sfilter = ""
        rows = self.side()
        self.point()
        if self.mode == "open" and not self.in_tab(self.opened):  # open the first of this tab instead
            self.ssel = next((i for i, e in enumerate(rows) if e["kind"] in ("playlist", "album")), 0)
            self.apply()

    def to_side(self):  # from 'Playing now', land on the playlist that's playing
        if (
            self.focus == "main"
            and self.mode == "now"
            and self.lib.ctx in self.local.lists
            and self.in_tab(self.lib.ctx)
            and self.view()
            and self.view()["uri"] == self.lib.ctx
        ):
            self.show("open", self.lib.ctx)
            self.point()
        self.focus = "side"

    def move(self, d, col=None):
        if (col or self.focus) == "side":
            rows = self.side()
            if rows:
                self.ssel = max(0, min(len(rows) - 1, self.ssel + d))
                self.apply()
            return
        rows = self.results() if self.mode == "search" else self.rows
        at = max(0, min(len(rows) - 1, self.sel + d))
        way = 1 if d > 0 else -1
        while self.mode == "search" and 0 <= at < len(rows) and rows[at]["kind"] == "head":
            at += way
        if 0 <= at < len(rows):
            self.sel = at
        elif way < 0:
            self.top = 0  # show the heading above the first row
        self.touched = time.monotonic()

    # ---- online pages ----
    def enter(self, title, kind, id_, **info):
        if self.trail:
            self.trail[-1][2:] = self.sel, self.top
        else:
            self.base = self.sel, self.top
        self.trail.append([self.web.page(kind, id_, **info), title, 0, 0])
        self.sel = self.top = 0

    def up(self):  # back one page
        self.trail.pop()
        self.sel, self.top = self.trail[-1][2:] if self.trail else self.base

    def resolve(self, e, page):  # an online song -> (track id, the album to play it from)
        self.lib.names.setdefault(e["tid"], [e["name"], e["artist"], e["ms"]])
        return e["tid"], page["uri"] if page.get("uri") and e["tid"] in page["ids"] else e["uri"]

    def say(self, text):
        self.notice = text, time.monotonic() + 5

    def enqueue(self):  # the selected song: into the queue, or out of it again
        self.touched = time.monotonic()
        if self.mode == "search":
            rows = self.results()
            e = rows[self.sel] if self.sel < len(rows) else {}
            name = e.get("name")
            if e.get("kind") == "track":
                tid = e["id"]
                album = self.local.albums.get(tid)
                uri = "spotify:album:" + album if album else None
            elif e.get("kind") == "song":
                tid, uri = self.resolve(e, self.trail[-1][0])
            else:
                self.say("only songs can be queued")
                return
        else:
            v = self.view()
            if not v or self.sel >= len(self.rows):
                return
            tid, uri, name = v["ids"][self.rows[self.sel]], v["uri"], None
            if self.mode == "queue":
                self.queue.toggle(tid, uri, "")
                return
        name = name or self.lib.names.get(tid, ["song"])[0]
        if self.lib.gone(tid):
            self.refused(tid)
            return
        added = self.queue.toggle(tid, uri, name)
        self.say(("queued “%s”" if added else "took “%s” out of the queue") % name)

    # ---- keys ----
    def clear_side(self):
        self.sfilter = ""
        self.smade = None
        self.side()

    def stop_typing(self):  # the pane went out of sight
        if self.typing == "side":
            self.clear_side()
        self.typing = None

    def type_key(self, k):
        t = self.typing
        if k in ("up", "down"):
            self.move(-1 if k == "up" else 1)
        elif k == "queue":
            t != "side" and self.enqueue()
        elif k in ("pgup", "pgdn"):
            self.move(-self.h if k == "pgup" else self.h)
        elif k in ("enter", "esc", "tab"):
            self.typing = None
            if t == "main" and k == "esc":
                self.filter = ""
                self.touched = 0.0
            elif t == "side":
                if k != "esc" and self.side():
                    self.apply()
                    self.focus = "main"
                self.clear_side()
            elif t == "search" and k == "enter":
                self.start()
        elif k == "backspace" or (len(k) == 1 and k.isprintable()):
            name = {"main": "filter", "side": "sfilter", "search": "query"}[t]
            s = getattr(self, name)
            setattr(self, name, s[:-1] if k == "backspace" else s + k)
            if t == "side":
                self.side()
                self.apply()
            else:
                self.sel = self.top = 0
                self.touched = time.monotonic()
            if t == "search":
                self.trail = []

    def key(self, k):  # True if the key was ours
        if self.typing:
            self.type_key(k)
            return True
        step = {
            "up": -1,
            "k": -1,
            "down": 1,
            "j": 1,
            "pgup": -self.h,
            "pgdn": self.h,
            "home": -(10**6),
            "g": -(10**6),
            "end": 10**6,
            "G": 10**6,
        }.get(k)
        left = self.focus == "side"
        if step:
            self.move(step)
        elif k == "1":
            self.show("now")
            self.point()
            self.focus = "main"
            self.filter = ""
            self.touched = 0.0
        elif k in ("2", "4"):
            self.local.refresh()
            self.set_tab("playlists" if k == "2" else "albums")
            self.to_side()
        elif k == "3":
            self.local.refresh()
            there = self.mode == "search" and not left
            self.show("search")
            self.point()
            self.focus = "main"
            if there or not self.trail:  # a new search, unless coming back to pages being browsed
                self.trail = []
                self.query = ""
                self.sel = self.top = 0
                self.typing = "search"
        elif k == "tab" and left:
            self.focus = "main"
        elif k == "tab":
            self.to_side()
        elif k in ("esc", "backspace") and not left and self.filter:
            self.filter = ""
            self.touched = 0.0
        elif k in ("h", "left", "esc", "backspace") and not left and self.mode == "search" and self.trail:
            self.up()
        elif k in ("h", "left") and left:  # shut the folder, or go up to the one this playlist is in
            e = self.side()[self.ssel] if self.side() else {}
            if e.get("kind") == "folder" and not e["closed"]:
                self.fold(e, True)
            elif e.get("folder"):
                self.select(e["folder"])
        elif k in ("h", "left", "esc", "backspace"):
            self.to_side()
        elif k in ("l", "right", "enter") and left:
            e = self.side()[self.ssel] if self.side() else None
            if e and e["kind"] == "folder":
                if k == "enter" or e["closed"]:
                    self.fold(e, not e["closed"])
            elif e:
                self.focus = "main"
                if self.mode == "search" and not self.query:
                    self.typing = "search"
        elif k in ("l", "right"):
            self.mode == "search" and self.start(opening=True)
        elif k == "enter":
            self.start()
        elif k in ("queue", "e"):  # shift+enter, which many terminals send as a plain enter
            self.say("pick a song on the right to queue it") if left else self.enqueue()
        elif k == "o":
            if left and self.side() and self.side()[self.ssel]["kind"] == "folder":
                return True
            if self.mode == "search" and not left and self.trail and self.trail[-1][0].get("uri"):
                self.play(None, self.trail[-1][0]["uri"], False)
            v = self.mode != "search" and self.view()
            if v and v["uri"]:
                self.play(None, v["uri"], False)
        elif k == "/":
            self.typing = "side" if left else "search" if self.mode == "search" else "main"
            if self.typing == "search" and self.trail:
                self.trail = []
                self.sel = self.top = 0
            if self.typing == "main":
                self.filter = ""
                self.sel = 0
                self.touched = time.monotonic()
        elif k == "a":
            vs = self.lib.views
            was = self.mode
            self.show("now")
            self.point()
            v = self.view()
            if v and was == "now":
                self.uri = vs[(vs.index(v) + 1) % len(vs)]["uri"] if v in vs else None
            self.filter = ""
            self.touched = 0.0
        else:
            return False
        return True

    def start(self, opening=False):  # play (or open) the selected row on the right; opening: never play
        self.touched = time.monotonic()
        if self.mode == "search":
            rows = self.results()
            if self.sel >= len(rows):
                return
            e = rows[self.sel]
            kind = e["kind"]
            if kind == "playlist":
                self.show("open", e["uri"])
                self.point()
            elif kind == "online":
                q = self.query.strip()
                self.enter("all of Spotify  " + q, "find", q)
            elif kind == "artist":
                self.enter(e["name"], "artist", e["id"], name=e["name"])
            elif kind == "album":
                self.enter(
                    e["name"] + "  " + e["artist"], "album", e["id"], name=e["name"], artist=e["artist"]
                )
            elif opening or kind == "head":
                return
            elif kind == "song":
                self.play(*self.resolve(e, self.trail[-1][0]), False)
            elif e["kind"] == "track":
                album = self.local.albums.get(e["id"])
                self.play(e["id"], "spotify:album:" + album if album else None, False)
            return
        v = self.view()
        if not v or self.sel >= len(self.rows):
            return
        i = self.rows[self.sel]
        now = self.playing_row(v)
        if self.mode == "queue":
            self.queue.take(v["ids"][i])
            return
        self.play(v["ids"][i], v["uri"], v["uri"] == self.lib.ctx and now is not None and i == now + 1)
        if self.filter:
            self.filter = ""
            self.sel = i  # back to the whole list, on the song just picked

    def column(self, x):
        return self.focus if not self.sw else "side" if x <= self.sw + 1 else "main"

    def wheel(self, x, d):
        self.move(d, self.column(x))

    def click(self, x, line):  # within the pane; click selects, click again plays
        col = self.column(x)
        line -= 2
        if self.typing:
            self.type_key("tab") if self.typing == "side" else setattr(self, "typing", None)
        self.focus = col
        if col == "side" and line == -2:  # the tabs: 'playlists  albums'
            self.set_tab(TABS[x > len(TABS[0])])
            return
        if not 0 <= line < self.h:
            return
        if col == "side":
            if self.stop + line < len(self.side()):
                self.ssel = self.stop + line
                e = self.side()[self.ssel]
                self.apply()
                if e["kind"] == "folder":
                    self.fold(e, not e["closed"])
            return
        i = self.top + line
        if i >= len(self.results() if self.mode == "search" else self.rows):
            return
        if self.mode == "search" and self.results()[i]["kind"] == "head":
            return
        if i == self.sel and time.monotonic() - self.touched < 5:
            self.start()
        else:
            self.sel = i
            self.touched = time.monotonic()

    # ---- drawing: each column is a title, a rule and self.h rows ----
    def scrolled(self, sel, top, n):  # keep the selection on screen
        sel = max(0, min(sel, n - 1))
        top = max(sel - self.h + 1, min(top, sel))
        return sel, max(0, min(top, n - self.h))

    def title_line(self, col, left, right, w, C):
        right = cell(right, min(width(right), max(0, w - 4)))
        return (
            (C["mauve"] + C["B"] if self.focus == col else C["dim"])
            + cell(left, w - width(right))
            + C["R"]
            + C["dim"]
            + right
            + C["R"]
        )

    def draw_side(self, w, C, playing):
        rows = self.side()
        self.ssel, self.stop = self.scrolled(self.ssel, self.stop, len(rows))
        R = C["R"]
        key = (
            self.smade,
            self.ssel,
            self.stop,
            self.focus,
            self.typing,
            self.lib.ctx,
            self.local.state,
            w,
            self.x0,
            self.h,
            playing,
        )
        if self.cache.get("side", (None,))[0] == key:
            return self.cache["side"][1]
        if self.typing == "side":
            out = [self.title_line("side", "/" + self.sfilter + "▏", "", w, C)]
        else:  # the tab on show bright, the other dim
            on = C["mauve"] + C["B"] if self.focus == "side" else C["text"]
            tabs = "  ".join((on if t == self.tab else C["dim"]) + t + R for t in TABS)
            out = [tabs + " " * max(0, w - width("  ".join(TABS)))]
        for j, e in enumerate(rows[self.stop : self.stop + self.h]):
            bg = (C["sel"] if self.focus == "side" else C["sel2"]) if self.stop + j == self.ssel else ""
            kind = e["kind"]
            pad = " " * e.get("depth", 0)
            if kind == "folder":
                on = e["closed"] and self.lib.ctx in e["uris"]
                n = str(len(e["uris"])) if e["closed"] and w >= 24 else ""
                nw = 5 if n else 0
                line = (
                    (C["green"] if on else C["dim"])
                    + ("▸ " if e["closed"] else "▾ ")
                    + ("" if on else C["lav"])
                    + cell(pad + e["name"], w - 2 - nw)
                    + (C["dim"] + to(self.x0 + w - nw) + n.rjust(nw) if n else "")
                )  # green: the playlist that's on is in there
            elif kind not in ("playlist", "album"):
                line = C["lav"] + cell({"now": "♪ ", "search": "/ ", "queue": "+ "}[kind] + e["name"], w)
            else:  # a playlist, or an album with its artist after the name, dim
                on = e["uri"] == self.lib.ctx
                n = str(len(e["ids"])) if w >= 24 and (e["ids"] or kind == "playlist") else ""
                nw = 5 if n else 0
                name = fit(pad + e["name"], w - 2 - nw)
                line = (
                    (C["green"] + ("󰐊 " if playing else "󰏤 ") if on else "  ")
                    + (C["mauve"] + C["B"] if on else C["text"])
                    + name
                    + R
                    + bg
                    + C["dim"]
                    + cell("  " + e["artist"] if kind == "album" else "", w - 2 - nw - width(name))
                    + to(self.x0 + w - nw)
                    + n.rjust(nw)
                )
            out.append(bg + line + R)
        albums = self.tab == "albums"
        have = self.local.saved if albums else self.local.rows
        if not have or not rows:
            note = (
                "no %s matches" % ("album" if albums else "playlist")
                if have
                else {"reading": "reading library…", "missing": "no library found"}.get(
                    self.local.state, "no saved albums" if albums else ""
                )
            )
            out.append(C["dim"] + cell("  " + note, w) + R)
        out = (out + [" " * w] * self.h)[: self.h + 1]
        self.cache["side"] = key, out
        return out

    def song(self, w, C, lead, t, on, bg, artists, tid=None):  # one track row
        title, artist, ms = t or ("…", "", 0)
        R = C["R"]
        gone = bool(tid) and self.lib.gone(tid)
        place = self.queue.place(tid) if tid and self.mode != "queue" else 0
        if gone and not on:
            C = {**C, "text": C["off"], "lav": C["off"], "dim": C["off"]}
        aw = (w - 13) * 2 // 5 if artists and w >= 44 else 0
        end = self.x0 + w - 7
        return (
            bg
            + (C["green"] if on else C["dim"])
            + lead
            + "  "
            + (C["mauve"] + C["B"] if on else C["text"])
            + cell(title, w - width(lead) - 9 - (aw + 2 if aw else 0))
            + R
            + bg
            + (C["lav"] + to(end - aw - 2) + "  " + cell(artist, aw) if aw else "")
            + (C["green"] if place else C["dim"])
            + to(end)
            + ("n/a" if gone else "next %d" % place if place else mmss(ms / 1000) if ms else "").rjust(7)
            + R
        )

    def draw_main(self, w, C, playing):
        if self.mode == "queue" and not self.queue.items:
            self.show("now")
            self.point()  # the last one has started
        idle = self.idle()
        key = (
            self.lib.version,
            self.local.version,
            self.lib.ctx,
            self.mode,
            self.opened,
            self.uri,
            self.filter,
            self.query,
            self.typing,
            self.focus,
            self.cur,
            self.title,
            idle,
            w,
            self.x0,
            self.h,
            playing,
            self.lib.note,
            len(self.trail),
            self.trail and id(self.trail[-1][0]),
            self.web.version,
            self.made,
            self.queue.version,
        )
        hit = self.cache.get("main")
        if hit and hit[0] == key and hit[1] == (self.sel, self.top):
            return hit[2]
        out = (
            self.draw_search(w, C, playing)
            if self.mode == "search"
            else self.draw_tracks(w, C, playing, idle)
        )
        out = (out + [" " * w] * self.h)[: self.h + 1]
        self.cache["main"] = key, (self.sel, self.top), out
        return out

    def selection(self, C, row):  # background of a row in the right column
        if row != self.sel:
            return ""
        return C["sel"] if self.focus == "main" else C["sel2"]

    def draw_tracks(self, w, C, playing, idle):  # a playlist, an album or the queue
        v = self.view()
        if not v:
            note = self.lib.note or "Finding the track list…"
            return [self.title_line("main", "playing now", "", w, C), C["dim"] + cell(note, w) + C["R"]]
        self.rows = self.visible(v)
        now = self.playing_row(v)
        ids = v["ids"]
        if idle and now is not None:
            self.sel = now
            self.top = now - self.h // 2
        self.sel, self.top = self.scrolled(self.sel, self.top, len(self.rows))
        shown = self.rows[self.top : self.top + self.h]
        self.lib.need(ids if self.filter else [ids[i] for i in shown])  # filtering needs every title
        if self.filter or self.typing == "main":
            name = "/" + self.filter + ("▏" if self.typing == "main" else "")
            count = "  %d found" % len(self.rows)
        else:
            name = v["name"] if v["kind"] == "playlist" else v.get("label", v["kind"]) + "  " + v["name"]
            count = "  top tracks" if v["kind"] == "artist" else "  %d tracks" % len(ids)
        out = [self.title_line("main", name, count, w, C)]
        if not ids and v["kind"] == "album":
            note = "couldn't load it from open.spotify.com" if v["uri"] in self.lib.failed else "Loading…"
            out.append(C["dim"] + cell(note, w) + C["R"])
        artists = v["kind"] != "album" or v.get("label") == "compilation"
        digits = len(str(len(ids)))
        for row, i in enumerate(shown, self.top):
            on = i == now
            lead = cell(PLAYING[playing], digits) if on else str(i + 1).rjust(digits)
            track = self.lib.names.get(ids[i])
            out.append(self.song(w, C, lead, track, on, self.selection(C, row), artists, ids[i]))
        return out

    def draw_search(self, w, C, playing):  # results from the library, or an online page
        rows = self.results()
        page, title = self.trail[-1][:2] if self.trail else (None, "")
        headed = bool(rows) and rows[0]["kind"] == "head"
        if self.sel == 0 and headed:
            self.sel = 1
        self.sel, self.top = self.scrolled(self.sel, self.top, len(rows))
        if self.sel == 1 and self.h > 1 and headed:
            self.top = 0
        n = sum(e["kind"] not in ("online", "head") for e in rows)
        if page:
            out = [self.title_line("main", "‹ " + title, "  %d" % n if n else "", w, C)]
        else:
            name = "search  " + self.query + ("▏" if self.typing == "search" else "")
            out = [self.title_line("main", name, "  %d found" % n if rows else "", w, C)]
        if not rows:
            note = page["note"] if page else "type a song, artist, album or playlist"
            return out + [C["dim"] + cell(note, w) + C["R"]]
        for row, e in enumerate(rows[self.top : self.top + self.h], self.top):
            out.append(self.result_row(e, row, page, w, C, playing))
        return out

    def result_row(self, e, row, page, w, C, playing):
        kind, bg, R = e["kind"], self.selection(C, row), C["R"]
        if kind == "head":
            return C["dim"] + cell(e["name"], w) + R
        if kind == "track":  # a song from the library
            on = self.playing(e["id"])
            lead = PLAYING[playing] if on else " "
            return self.song(w, C, lead, self.lib.names.get(e["id"]), on, bg, True, e["id"])
        if kind == "song":  # an online one, numbered if this is an album
            on = self.cur is not None and (
                self.playing(e["tid"]) or (bool(self.title) and e["name"] == self.title)
            )
            lead = PLAYING[playing] if on else " "
            if page and page.get("artist") is not None:
                lead = PLAYING[playing] + " " if on else str(row + 1).rjust(2)
            return self.song(w, C, lead, (e["name"], e["artist"], e["ms"]), on, bg, True, e["tid"])
        if kind == "playlist":
            return bg + C["lav"] + cell("≡  " + e["name"], w - 12) + C["dim"] + "    playlist" + R
        if kind == "artist":
            info = to(self.x0 + w - 13) + e["info"].rjust(13)
            return bg + C["text"] + cell("   " + e["name"], w - 13) + C["dim"] + info + R
        if kind == "album":
            who = e["artist"] if not page or page.get("name") is None else ""
            aw = (w - 13) * 2 // 5 if who and w >= 44 else 0
            end = self.x0 + w - 7
            name = C["text"] + cell("   " + e["name"], w - 7 - aw)
            return (
                bg
                + name
                + C["lav"]
                + to(end - aw)
                + cell(who, aw)
                + C["dim"]
                + to(end)
                + e["year"].rjust(7)
                + R
            )
        return bg + C["lav"] + cell("↗  " + e["name"], w) + R  # the offer to search online

    def hints(self):
        if time.monotonic() < self.notice[1]:
            return self.notice[0]
        if self.typing:
            return (
                "↑↓ pick   ⏎ "
                + {"search": "go", "side": "open", "main": "done"}[self.typing]
                + "   esc cancel"
            )
        if self.focus == "side" and self.side() and self.side()[self.ssel]["kind"] == "folder":
            return "⏎ open or close   h close   / filter   3 search   1 playing now"
        if self.focus == "side":
            other = "4 albums" if self.tab == "playlists" else "2 playlists"
            return "l open   o play it   / filter   " + other + "   3 search   1 playing now"
        if self.mode == "search" and self.trail:
            return (
                "h back   l open   ⏎ play   e queue"
                + ("   o play album" if self.trail[-1][0].get("uri") else "")
                + "   / new search"
            )
        if self.mode == "queue":
            return "h library   ⏎ play now   e take out"
        more = ""
        if self.mode == "now" and len(self.lib.views) > 1:
            more = "   a album/artist"
        return (
            "h library   ⏎ play   e queue   / "
            + ("edit" if self.mode == "search" else "find   3 search")
            + (more or ("   1 playing now" if self.mode != "now" else ""))
        )

    def draw(
        self, w, h, C, playing, x0=1
    ):  # C: colour escapes; x0: screen column; returns h lines of width w
        self.x0 = x0
        self.h = max(1, h - 4)
        R, L = C["R"], C["line"]
        foot = C["dim"] + cell(self.hints(), w) + R
        if w >= self.SPLIT:
            sw = self.sw = max(22, min(36, w * 3 // 10))
            mw = w - sw - 3
            a = self.draw_side(sw, C, playing)
            self.x0 = x0 + sw + 3
            b = self.draw_main(mw, C, playing)
            last = self.cache.get("both")
            if not (last and last[0] is a and last[1] is b and last[2] == (w, h)):
                body = [x + to(x0 + sw) + L + " │ " + R + y for x, y in zip(a, b)]
                last = self.cache["both"] = a, b, (w, h), body
            body = last[3]
            t = L + "─" * (sw + 1) + "%s" + "─" * (mw + 1) + R
            rules = t % "┬", t % "┴"
        else:
            self.sw = 0
            rules = (L + "─" * w + R,) * 2
            body = self.draw_side(w, C, playing) if self.focus == "side" else self.draw_main(w, C, playing)
        return (body[:1] + [rules[0]] + body[1:] + [rules[1], foot])[:h]
