"""Searching and browsing all music for nowplaying, without playing anything and without a login.
Everything listed here exists on Spotify, can be played in your country, and carries Spotify's own id:
  - artists and albums come from the data inside the public open.spotify.com pages
  - Spotify has no public search, so Deezer's is asked what a query means; each answer is then looked up on Spotify,
    and left out if it isn't there
  - an artist the Spotify app has never stored is matched through MusicBrainz, which links the same artist on both
"""

import base64
import json
import re
import threading
import time
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .common import AGENT, bare, clean, debug, fetch, fold, norm


def deezer(path, **q):
    d = json.loads(fetch("https://api.deezer.com/" + path + "?" + urllib.parse.urlencode(q)))
    if "error" in d:
        raise ValueError(d["error"])
    return d.get("data") or []


def spotify(kind, id_):  # the data a public Spotify page is made from
    h = fetch("https://open.spotify.com/%s/%s" % (kind, id_)).decode(errors="replace")
    d = json.loads(base64.b64decode(re.search(r'<script id="initialState"[^>]*>(.*?)</script>', h, re.S)[1]))[
        "entities"
    ]["items"]
    return d["spotify:%s:%s" % (kind, id_)]


def dig(d, *path):  # d[a][b]..., or {} / [] where something is missing
    for k in path:
        d = (d or {}).get(k) if isinstance(d, dict) else None
    return d or ([] if path[-1] == "items" else {})


def short(title):
    return norm(re.sub(r"\s*[\(\[].*|\s+-\s.*", "", title)) or norm(
        title
    )  # without (Deluxe Edition), - Remastered


class Web:
    def __init__(self, lib):
        self.lib = lib
        self.store = {}
        self.version = 0
        self.people = {}  # artist id -> artist_data()
        self.ids = {}  # norm(name) -> artist id
        self.pool = ThreadPoolExecutor(6)
        self.asked = 0.0

    def page(self, kind, id_, **info):  # dict(rows=[...], note='') at once; filled in by a thread
        key = kind, str(id_).casefold() if kind == "find" else id_
        hit = self.store.get(key)
        if hit and not (hit.get("failed") and time.monotonic() - hit["failed"] > 5):
            return hit
        p = self.store[key] = dict(
            rows=[], note="Searching…" if kind == "find" else "Loading…", uri=None, **info
        )
        threading.Thread(target=self.load, args=(kind, id_, p), daemon=True).start()
        return p

    def load(self, kind, id_, p):
        try:
            p["rows"] = getattr(self, kind)(id_, p)
            p["note"] = "" if p["rows"] else "nothing found on Spotify"
        except Exception:
            debug("%s %s" % (kind, id_))
            p["note"] = "could not reach the online catalogue"
            p["failed"] = time.monotonic()
        self.version += 1

    def each(self, fn, things):  # fn for all of them at once; None where it failed
        def safe(x):
            try:
                return fn(x)
            except Exception:
                debug("online")
                return None

        return list(self.pool.map(safe, things))

    # ---- rows ----
    def song(self, tid, name, artist, ms, album):
        return dict(
            kind="song", tid=tid, name=name, artist=artist, ms=ms, uri=album and "spotify:album:" + album
        )

    def known(self, tid, album=None):  # a song row from what we know about the id
        t = self.lib.names.get(tid) or ["", "", 0]
        return self.song(tid, *t[:3], album or self.lib.local.albums.get(tid))

    # ---- artists and albums, as Spotify has them ----
    def artist_data(self, id_):  # -> dict(name, releases {id: row}, top [song rows], like [artist rows])
        if id_ in self.people:
            return self.people[id_]
        a = spotify("artist", id_)
        name = clean(dig(a, "profile").get("name"))
        disc = a.get("discography") or {}
        got = {}

        def add(r):
            rid = str(r.get("uri", ""))[-22:]
            if len(rid) == 22 and dig(r, "playability").get("playable") is not False:
                got.setdefault(
                    rid,
                    dict(
                        kind="album",
                        id=rid,
                        name=clean(r.get("name")),
                        artist=name,
                        type=r.get("type") or "",
                        year=str(dig(r, "date").get("year") or ""),
                    ),
                )

        for group in ("albums", "singles", "compilations"):
            for x in dig(disc, group, "items"):
                for r in dig(x, "releases", "items")[:1]:
                    add(r)
        popular = dig(disc, "popularReleasesAlbums", "items")
        for r in popular:
            add(r)
        try:  # an album's page names ten more by the same artist
            for x in dig(spotify("album", next(iter(got))), "moreAlbumsByArtist", "items"):
                for r in dig(x, "discography", "popularReleasesAlbums", "items"):
                    add(r)
        except Exception:
            pass
        have = {norm(r["name"]) for r in got.values()}
        for r in list(self.lib.local.releases.values()):  # and the app has stored some itself
            if r["by"] == {id_} and r["id"] not in got and norm(r["name"]) not in have:
                have.add(norm(r["name"]))
                got[r["id"]] = dict(kind="album", id=r["id"], name=r["name"], artist=name, type="", year="")
        top = []
        for x in dig(disc, "topTracks", "items"):
            t = x.get("track") or {}
            tid = str(t.get("uri", ""))[-22:]
            if len(tid) == 22 and not self.lib.gone(tid):
                ms = (self.lib.names.get(tid) or ("", "", 0))[2]
                who = ", ".join(clean(dig(y, "profile").get("name")) for y in dig(t, "artists", "items"))
                top.append(
                    self.song(
                        tid,
                        clean(t.get("name")),
                        who or name,
                        ms,
                        str(dig(t, "albumOfTrack").get("uri") or "")[-22:] or None,
                    )
                )
        like = [
            dict(kind="artist", id=x["uri"][-22:], name=clean(dig(x, "profile").get("name")), info="")
            for x in dig(a, "relatedContent", "relatedArtists", "items")
        ]
        for x in like:
            self.ids.setdefault(norm(x["name"]), x["id"])
        self.people[id_] = d = dict(name=name, releases=got, top=top, like=like)
        return d

    def artist(self, id_, p):
        d = self.artist_data(id_)
        rows = [dict(kind="head", name="popular")] + d["top"] if d["top"] else []
        for kinds, label in (
            (("ALBUM",), "albums"),
            (("EP", "SINGLE"), "singles and EPs"),
            (("COMPILATION",), "compilations"),
            (("",), "more releases"),
        ):
            part = sorted(
                (r for r in d["releases"].values() if r["type"] in kinds),
                key=lambda r: r["year"],
                reverse=True,
            )
            if part:
                rows += [dict(kind="head", name="%s  %d" % (label, len(part)))] + part
        return rows + ([dict(kind="head", name="similar artists")] + d["like"] if d["like"] else [])

    def album(self, id_, p):  # songs that can't be played stay in, greyed out: the numbers are the album's
        uri = "spotify:album:" + id_
        got = self.lib.listing(uri)
        if not got:
            raise OSError
        p["uri"] = uri
        p["ids"] = set(got[1])
        return [self.known(i, id_) for i in got[1]]

    # ---- search ----
    def artist_id(self, name):
        return (self.lib.local.artists.get(fold(name)) or {}).get("id") or self.ids.get(norm(name))

    def look_up(self, a):  # a Deezer artist -> Spotify's id, through MusicBrainz (two questions, 1 s apart)
        def ask(path, **q):
            time.sleep(max(0, self.asked + 1.1 - time.monotonic()))
            self.asked = time.monotonic()
            return json.loads(
                fetch(
                    "https://musicbrainz.org/ws/2/"
                    + path
                    + "?"
                    + urllib.parse.urlencode(dict(q, fmt="json")),
                    agent=AGENT,  # MusicBrainz asks for a name and a way to get in touch
                )
            )

        try:
            rel = ask("url", resource="https://www.deezer.com/artist/%s" % a["id"], inc="artist-rels")[
                "relations"
            ][0]["artist"]["id"]
        except Exception:  # not linked there: the one artist with exactly this name, if there is just one
            same = [
                x["id"]
                for x in ask("artist", query='artist:"%s"' % a["name"].replace('"', ""), limit=10)["artists"]
                if norm(x["name"]) == norm(a["name"])
            ]
            if len(same) != 1:
                return None
            rel = same[0]
        for r in ask("artist/" + rel, inc="url-rels")["relations"]:
            m = re.search(
                r"open\.spotify\.com/artist/([0-9A-Za-z]{22})", r.get("url", {}).get("resource", "")
            )
            if m:
                self.ids[norm(a["name"])] = m[1]
                return m[1]

    def find(self, q, p):
        answers = self.each(
            lambda a: deezer(a[0], q=q, limit=a[1]),
            (("search/artist", 5), ("search/album", 15), ("search", 40)),
        )
        if all(a is None for a in answers):
            raise OSError
        artists, albums, songs = (a or [] for a in answers)
        nq = norm(q)
        asked = [a for a in artists if (n := norm(a["name"])) and (n in nq or nq in n)]
        if asked and not any(self.artist_id(a["name"]) for a in asked):
            self.each(self.look_up, asked[:1])  # slow, so only when it matters
        found = {}  # the artists in the answers: id -> data
        count = Counter(
            i
            for x in artists[:4] * 3 + [y.get("artist") or {} for y in albums + songs]
            if (i := self.artist_id(x.get("name") or ""))
        )
        ids = [i for i, _ in count.most_common(8)]
        for i, d in zip(ids, self.each(self.artist_data, ids)):
            if d:
                found[i] = d
        rows = []
        people = {}
        for a in artists:
            i = self.artist_id(a["name"])
            if i in found and i not in people:
                people[i] = dict(
                    kind="artist", id=i, name=found[i]["name"], info="%d releases" % len(found[i]["releases"])
                )
        if people:
            rows += [dict(kind="head", name="artists")] + list(people.values())[:4]

        def release(artist, title):  # Spotify's copy of an album: the exact name first, then any edition
            rs = found.get(artist, {}).get("releases", {}).values()
            return next((r for r in rs if norm(r["name"]) == norm(title)), None) or next(
                (r for r in rs if short(r["name"]) == short(title)), None
            )

        discs = {}
        for a in albums:
            r = release(self.artist_id((a.get("artist") or {}).get("name") or ""), a.get("title") or "")
            if r:
                discs.setdefault(r["id"], r)
        if discs:
            rows += [dict(kind="head", name="albums")] + list(discs.values())[:8]
        p["rows"] = rows
        self.version += 1  # the songs take a little longer

        loc, gone = self.lib.local, self.lib.gone
        out, todo = {}, {}

        def stored(t):  # known to the app already?
            who = norm(t["artist"]["name"])
            for i in (
                loc.isrc.get(t.get("isrc") or "-", [])
                + loc.by_name.get((norm(t["title"]), who), [])
                + loc.by_name.get((norm(bare(t["title"])), who), [])
            ):
                if not gone(i):
                    return self.known(i)
            top = found.get(self.artist_id(t["artist"]["name"]), {}).get("top", ())
            return next((s for s in top if norm(bare(s["name"])) == norm(bare(t["title"]))), None)

        for n, t in enumerate(songs):
            out[n] = stored(t)
            if not out[n]:
                r = release(self.artist_id(t["artist"]["name"]), (t.get("album") or {}).get("title") or "")
                if r:
                    todo.setdefault(r["id"], []).append(n)
        todo = dict(list(todo.items())[:12])
        for (rid, wanted), got in zip(
            todo.items(), self.each(lambda r: self.lib.listing("spotify:album:" + r), todo)
        ):
            by = (
                {
                    norm(bare(self.lib.names[i][0])): i
                    for i in reversed(got[1])
                    if i in self.lib.names and not gone(i)
                }
                if got
                else {}
            )
            for n in wanted:
                i = by.get(norm(bare(songs[n]["title"])))
                if i:
                    out[n] = self.known(i, rid)
        first = [
            s for i, d in found.items() if norm(d["name"]) == nq for s in d["top"]
        ]  # an artist's name: their best known songs lead
        seen, picked = set(), []
        for s in first + [out[n] for n in range(len(songs))]:
            if (
                s
                and (key := (norm(s["name"]), norm(s["artist"].split(",")[0]))) not in seen
                and self.lib.real(s["tid"]) not in seen
            ):
                seen |= {key, self.lib.real(s["tid"])}
                picked.append(s)
        return rows + ([dict(kind="head", name="songs")] + picked if picked else [])
