"""Searching and browsing all of Spotify, without playing anything and without a login. Everything listed here
exists on Spotify, can be played in your country, and carries Spotify's own id:
  - artists and albums come from the data inside the public open.spotify.com pages
  - Spotify has no public search, so Deezer's is asked what a query means; each answer is then looked up on
    Spotify, and left out if it isn't there
  - an artist the Spotify app has never stored is matched through MusicBrainz, which has links to both
"""

import base64
import contextlib
import json
import math
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .common import AGENT, background, bare, clean, debug, fetch, norm
from .search import section, song


def deezer(path, **query):
    got = json.loads(fetch("https://api.deezer.com/" + path, **query))
    if "error" in got:
        raise ValueError(got["error"])
    return got.get("data") or []


def spotify(kind, id_):  # the data a public Spotify page is made from
    page = fetch(f"https://open.spotify.com/{kind}/{id_}").decode(errors="replace")
    state = re.search(r'<script id="initialState"[^>]*>(.*?)</script>', page, re.S)[1]
    return json.loads(base64.b64decode(state))["entities"]["items"][f"spotify:{kind}:{id_}"]


def dig(d, *path):  # d[a][b]…, or {} where something is missing
    for key in path:
        d = d.get(key) if isinstance(d, dict) else None
    return d or {}


def ident(d):  # the id at the end of its address
    uri = str(d.get("uri") or "")
    return uri[-22:] if len(uri) > 22 else ""


def short(title):  # without (Deluxe Edition), - Remastered
    return norm(re.sub(r"\s*[(\[].*|\s+-\s.*", "", title)) or norm(title)


class Web:
    def __init__(self, lib):
        self.lib = lib
        self.pages = {}
        self.people = {}  # artist id -> artist_data()
        self.ids = {}  # norm(name) -> id, of artists that the app may not know
        self.pool = ThreadPoolExecutor(6)
        self.asked = 0.0  # when MusicBrainz last was

    def page(self, kind, id_, **info):  # -> dict(rows, note, uri, …) at once: a thread fills it in
        key = kind, id_.casefold() if kind == "find" else id_
        page = self.pages.get(key)
        if not page or time.monotonic() - page["failed"] > 5:
            note = "Searching…" if kind == "find" else "Loading…"
            page = self.pages[key] = dict(rows=[], note=note, uri=None, failed=math.inf, **info)
            background(self.load, getattr(self, kind), id_, page)
        return page

    def load(self, job, id_, page):
        try:
            page["rows"] = job(id_, page)
            page["note"] = "" if page["rows"] else "nothing found on Spotify"
        except Exception:
            debug(f"{job.__name__} {id_}")
            page.update(note="could not reach the online catalogue", failed=time.monotonic())
        self.lib.changed()

    def each(self, job, things):  # does all of them at once -> the results, None where it failed
        def safe(thing):
            try:
                return job(thing)
            except Exception:
                debug("looking online")

        return list(self.pool.map(safe, things))

    # ---- artists and albums, as Spotify has them ----
    def artist_data(self, id_):  # -> dict(name, releases {id: row}, top songs, similar artists)
        if id_ not in self.people:
            self.people[id_] = self.read_artist(id_)
        return self.people[id_]

    def read_artist(self, id_):
        a = spotify("artist", id_)
        name, releases = clean(dig(a, "profile").get("name")), {}

        def add(id_, title, kind="", year=""):
            row = dict(kind="album", id=id_, name=clean(title), artist=name, type=kind, year=str(year))
            releases.setdefault(id_, row)

        def add_all(found):
            for r in found:
                if ident(r) and dig(r, "playability").get("playable") is not False:
                    add(ident(r), r.get("name"), r.get("type") or "", dig(r, "date").get("year") or "")

        for group in ("albums", "singles", "compilations"):
            for x in dig(a, "discography", group, "items"):
                add_all(list(dig(x, "releases", "items"))[:1])
        add_all(dig(a, "discography", "popularReleasesAlbums", "items"))
        with contextlib.suppress(Exception):  # an album's page names ten more by the same artist
            for x in dig(spotify("album", next(iter(releases))), "moreAlbumsByArtist", "items"):
                add_all(dig(x, "discography", "popularReleasesAlbums", "items"))
        have = {norm(r["name"]) for r in releases.values()}
        for album, title in self.lib.local.albums_by(id_):  # and the app has stored some itself
            if norm(title) not in have:
                have.add(norm(title))
                add(album, title)

        tracks = [dig(x, "track") for x in dig(a, "discography", "topTracks", "items")]
        self.lib.local.load(map(ident, tracks))
        top = []
        for t in tracks:
            by = ", ".join(clean(dig(x, "profile").get("name")) for x in dig(t, "artists", "items"))
            known = self.lib.song(ident(t)) or {}
            if ident(t) and not self.lib.gone(ident(t)):
                album = ident(dig(t, "albumOfTrack"))
                top.append(song(ident(t), clean(t.get("name")), by or name, known.get("ms", 0), album))
        similar = [
            dict(kind="artist", id=ident(x), name=clean(dig(x, "profile").get("name")), info="")
            for x in dig(a, "relatedContent", "relatedArtists", "items")
        ]
        for x in similar:
            self.ids.setdefault(norm(x["name"]), x["id"])
        return dict(name=name, releases=releases, top=top, similar=similar)

    def artist(self, id_, page):
        a = self.artist_data(id_)
        rows = section("popular", a["top"])
        for label, *kinds in (
            ("albums", "ALBUM"),
            ("singles and EPs", "EP", "SINGLE"),
            ("compilations", "COMPILATION"),
            ("more releases", ""),
        ):
            part = [r for r in a["releases"].values() if r["type"] in kinds]
            part.sort(key=lambda r: r["year"], reverse=True)
            rows += section(f"{label}  {len(part)}", part)
        return rows + section("similar artists", a["similar"])

    def album(self, id_, page):  # songs that can't be played stay in, greyed out: the numbers are the album's
        uri = "spotify:album:" + id_
        _, ids = self.lib.listing(uri)
        if not ids:
            raise LookupError("a saved album whose page can't be read")
        self.lib.local.load(ids)
        rows = [dict(self.lib.song(i), album=id_) for i in ids]
        page["uri"] = uri
        return rows

    # ---- search ----
    def artist_id(self, name):
        return self.lib.local.artist_id(name) or self.ids.get(norm(name))

    def look_up(self, artist):  # one of Deezer's: its id on Spotify, through MusicBrainz
        def ask(path, **query):
            time.sleep(max(0, self.asked + 1.1 - time.monotonic()))  # as they ask
            self.asked = time.monotonic()
            return json.loads(fetch("https://musicbrainz.org/ws/2/" + path, AGENT, fmt="json", **query))

        name = artist["name"]
        try:
            links = ask("url", resource=f"https://www.deezer.com/artist/{artist['id']}", inc="artist-rels")
            id_ = links["relations"][0]["artist"]["id"]
        except Exception:  # not linked there: the one artist with exactly this name, if there is just one
            found = ask("artist", query='artist:"%s"' % name.replace('"', ""), limit=10)["artists"]
            (id_,) = [x["id"] for x in found if norm(x["name"]) == norm(name)]
        for link in ask("artist/" + id_, inc="url-rels")["relations"]:
            m = re.search(r"open\.spotify\.com/artist/(\w{22})", dig(link, "url").get("resource", ""))
            if m:
                self.ids[norm(name)] = m[1]

    def find(self, q, page):
        searches = ("search/artist", 5), ("search/album", 15), ("search", 40)
        answers = self.each(lambda s: deezer(s[0], q=q, limit=s[1]), searches)
        if answers == [None] * 3:
            raise OSError("Deezer did not answer")
        artists, albums, songs = (answer or [] for answer in answers)
        by = lambda x: dig(x, "artist").get("name") or ""
        meant = [a for a in artists if (n := norm(a["name"])) and (n in norm(q) or norm(q) in n)]
        if meant and not any(self.artist_id(a["name"]) for a in meant):
            self.each(self.look_up, meant[:1])  # slow, so only when it matters
        names = [a["name"] for a in artists]
        count = Counter(filter(None, map(self.artist_id, names[:4] * 3 + [by(x) for x in albums + songs])))
        ids = [i for i, _ in count.most_common(8)]
        found = {i: a for i, a in zip(ids, self.each(self.artist_data, ids)) if a}

        def release(artist, title):  # Spotify's copy of an album: the exact name first, then any edition
            releases = dig(found, self.artist_id(artist), "releases").values()
            same = lambda key: (r for r in releases if key(r["name"]) == key(title))
            return next(same(norm), None) or next(same(short), None)

        people = {}
        for i in map(self.artist_id, names):
            if i in found:
                info = f"{len(found[i]['releases'])} releases"
                people[i] = dict(kind="artist", id=i, name=found[i]["name"], info=info)
        discs = {r["id"]: r for a in albums if (r := release(by(a), a.get("title") or ""))}
        rows = section("artists", list(people.values())[:4]) + section("albums", list(discs.values())[:8])
        page["rows"] = rows
        self.lib.changed()  # the songs take a little longer

        plays = lambda s: not self.lib.gone(s["id"])
        same = lambda s, title: norm(bare(s["name"])) == norm(bare(title))
        out, todo = [], {}
        # each is known to the app, or among the artist's best known, or else on the page of its album
        for n, t in enumerate(songs):
            top = [s for s in dig(found, self.artist_id(by(t)), "top") if same(s, t["title"])]
            known = [*filter(plays, self.lib.local.same_songs(t.get("isrc"), t["title"], by(t))), *top]
            out.append(known[0] if known else None)
            disc = not known and release(by(t), dig(t, "album").get("title") or "")
            if disc:
                todo.setdefault(disc["id"], []).append(n)
        todo = dict(list(todo.items())[:12])
        for wanted, album in zip(todo.values(), self.each(lambda i: self.album(i, {}), todo)):
            for n in wanted:
                out[n] = next((s for s in album or [] if plays(s) and same(s, songs[n]["title"])), None)
        # after an artist's name their best known songs lead
        best = [s for a in found.values() if norm(a["name"]) == norm(q) for s in a["top"]]
        seen, picked = set(), []
        for s in filter(None, best + out):
            marks = {self.lib.real(s["id"]), (norm(s["name"]), norm(s["artist"].split(",")[0]))}
            if not marks & seen:
                picked.append(s)
            seen |= marks
        return rows + section("songs", picked)
