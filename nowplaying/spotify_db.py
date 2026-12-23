"""Reads the Spotify app's own local database (never writes to it) and saves what nowplaying's library needs:
playlists in sidebar order with folders, Liked Songs, the albums you saved, and title / artist / length / album of every
track it knows.
Only library records are read: no login or token.
It runs as a separate process (python -m nowplaying.spotify_db), so the pane never stalls.
"""

import bisect
import concurrent.futures
import functools
import gc
import glob
import hashlib
import json
import multiprocessing
import os
import re
import struct
import sys
import time
import urllib.parse
import zlib

from .common import cache_path, clean, fold, load_text, save_text, spotify_dirs
from .protobuf import fields, track_id, varint


def database():
    found = [d for p in spotify_dirs() for d in glob.glob(p + "/Users/*-user/primary.ldb")]
    return max(found, key=os.path.getmtime) if found else None


# ---- LevelDB, read-only ----
def unsnappy(b):  # the hot loop of a full read: kept to plain indexing
    _, i = varint(b, 0)
    o = bytearray()
    end = len(b)
    while i < end:
        t = b[i]
        k = t & 3
        if k == 0:
            n = t >> 2
            if n < 60:
                i += 1
            else:
                x = n - 59
                n = int.from_bytes(b[i + 1 : i + 1 + x], "little")
                i += 1 + x
            o += b[i : i + n + 1]
            i += n + 1
            continue
        if k == 1:
            n = ((t >> 2) & 7) + 4
            off = ((t >> 5) << 8) | b[i + 1]
            i += 2
        elif k == 2:
            n = (t >> 2) + 1
            off = b[i + 1] | b[i + 2] << 8
            i += 3
        else:
            n = (t >> 2) + 1
            off = int.from_bytes(b[i + 1 : i + 5], "little")
            i += 5
        p = len(o) - off
        if off <= 0 or p < 0:
            raise ValueError("bad copy")
        if off >= n:
            o += o[p : p + n]
        else:
            o += (o[p:] * (n // off + 1))[:n]
    return bytes(o)


def block(f, off, size):
    d, t = f[off : off + size], f[off + size]
    return (
        unsnappy(d) if t == 1 else zlib.decompress(d) if t == 2 else zlib.decompress(d, -15) if t == 4 else d
    )


def entries(d):
    end = len(d) - 4 - 4 * struct.unpack("<I", d[-4:])[0]
    i = 0
    k = b""
    while i < end:
        s, i = varint(d, i)
        u, i = varint(d, i)
        v, i = varint(d, i)
        k = k[:s] + d[i : i + u]
        i += u
        yield k, d[i : i + v]
        i += v


def table(f, prefixes=(b"",)):  # no prefix may start another one
    prefixes = sorted(prefixes)
    ft = f[-48:]
    _, i = varint(ft, 0)
    _, i = varint(ft, i)
    o, i = varint(ft, i)
    s, i = varint(ft, i)
    prev = b""
    for last, h in entries(
        block(f, o, s)
    ):  # the index: the last key of each block. Most blocks hold nothing we need
        low, high = prev, last[:-8]
        prev = high
        n = bisect.bisect_right(prefixes, high)  # the nearest prefix at or below the block's last key decides
        if not n or low[: len(prefixes[n - 1])] > prefixes[n - 1]:
            continue
        o, i = varint(h, 0)
        s, i = varint(h, i)
        for k, v in entries(block(f, o, s)):
            t = int.from_bytes(k[-8:], "little")
            yield k[:-8], t >> 8, t & 255, v


def log(f):
    i, rec = 0, b""
    while i + 7 <= len(f):
        left = 32768 - i % 32768
        if left < 7:
            i += left
            continue
        _, n, t = struct.unpack("<IHB", f[i : i + 7])
        if t == 0:
            i += left
            continue
        rec = (rec if t in (3, 4) else b"") + f[i + 7 : i + 7 + n]
        i += 7 + n
        if t not in (1, 4):
            continue
        seq, count = struct.unpack("<QI", rec[:12])
        j = 12
        for x in range(count):
            kind = rec[j]
            n, j = varint(rec, j + 1)
            k = rec[j : j + n]
            j += n
            v = b""
            if kind:
                n, j = varint(rec, j)
                v = rec[j : j + n]
                j += n
            yield k, seq + x, kind, v


SAVED = b"!col#col.alb#"  # the albums you saved, EPs and singles too: then '$spotify:album:…#'
LISTS = b"!pl#slc#", b"!pl#attr#", b"!col#col.trk#", SAVED
TRACKS = b"!xmeta#cache#\x01\x2a#"
PREFIXES = *LISTS, TRACKS
TRACK = re.compile(rb"!xmeta#cache#\x01\x2a#.spotify:track:([0-9A-Za-z]{22})", re.S)
ALBUM = b"!xmeta#cache#\x01\x29#"  # then '$spotify:album:…#': the album's own record, with its songs


def scan(job):  # some of the files -> {key: (seq, kind, value)}, the newest of each; track records decoded
    gc.disable()  # hundreds of thousands of records, no cycles: a short-lived process needs no collector
    paths, prefixes = job
    best = {}
    for path in paths:
        try:
            with open(path, "rb") as f:
                raw = f.read()
            for k, seq, kind, v in table(raw, prefixes) if path.endswith(".ldb") else log(raw):
                if (
                    k.startswith(prefixes)
                    and (not k.startswith(TRACKS) or TRACK.match(k))
                    and (k not in best or best[k][0] < seq)
                ):
                    best[k] = (seq, kind, v)
        except (OSError, ValueError, IndexError, struct.error, zlib.error):
            pass  # compacted away, or half written
    for k, (seq, kind, v) in best.items():
        if kind and k.startswith(TRACKS):
            try:
                best[k] = seq, kind, track(v)
            except (ValueError, IndexError, TypeError, AttributeError):
                best[k] = seq, 0, None  # unreadable: as good as gone
    return best


def workers():  # half the processor threads: about one a core, and room left for the music and the pane
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def load(d, prefixes, pool=None):  # the newest live value of each key that starts with one of these
    files = []
    for path in glob.glob(d + "/*.ldb") + glob.glob(d + "/*.log"):
        try:
            files.append((os.path.getsize(path), path))
        except OSError:
            pass
    shares = [[] for _ in range(3 * workers() if pool else 1)]  # a few each, so none waits on a slow one
    sizes = [0] * len(shares)
    for size, path in sorted(files, reverse=True):  # the biggest first, each to the lightest share
        n = sizes.index(min(sizes))
        shares[n].append(path)
        sizes[n] += size
    jobs = [(paths, prefixes) for paths in shares if paths]
    best = {}
    for part in pool.map(scan, jobs) if pool else map(scan, jobs):
        for k, e in part.items():
            if k not in best or best[k][0] < e[0]:
                best[k] = e
    return {k: v for k, (_, kind, v) in best.items() if kind}


def read(
    d, prefixes=PREFIXES, pool=None
):  # load(), then a second look for the records of the albums you saved
    db = load(d, prefixes, pool)
    keys = tuple(ALBUM + k[len(SAVED) :] for k in db if k.startswith(SAVED))
    return {**db, **load(d, keys, pool)} if keys else db


# ---- records ----
def text(v):
    return clean(v.decode(errors="replace")).strip()


def get(fs, n, default=b""):
    return next((v for k, v in fs if k == n), default)


def words(*parts):
    return "|".join(" %s " % fold(p) for p in parts)  # ' title | artists | album '


# artists and albums come back on track after track: work each out once
named, ident, folded = (functools.lru_cache(maxsize=1 << 16)(f) for f in (text, track_id, fold))


def track(v):
    """A spotify.metadata.Track record as [title, artists, ms, album id, album, isrc, first artist, its id, copy,
    popularity, search text, {other artist: id}].

    copy: "" = plays as it is, an id = Spotify plays that copy of the song instead, "none" = not available here."""
    f = fields(get(fields(get(fields(v), 2)), 2))
    first, artists, ids, audio, barred = {}, [], [], False, False
    for n, x in f:  # one look at each field
        if n not in first:
            first[n] = x
        if n == 4:
            artists.append(fields(x))
        elif n == 10:
            ids.append(x)
        elif n == 12:
            audio = True
        elif n == 11:
            barred = True
    al = fields(first.get(3, b""))
    gid = get(al, 1)
    ms = first.get(7, 0)
    ms = (ms >> 1) ^ -(ms & 1) if isinstance(ms, int) else 0  # zigzag
    isrc = next((get(e, 2).decode() for e in map(fields, ids) if get(e, 1) == b"isrc"), "")
    who = artists[0] if artists else []
    copy = ""
    if not audio and barred:  # no audio files, and a restriction
        other = get(fields(first.get(13, b"")), 1)
        copy = track_id(other) if len(other) == 16 else "none"
    heat = first.get(8, 0)
    title, names, album = (
        text(first.get(2, b"")),
        ", ".join(named(get(a, 2)) for a in artists),
        named(get(al, 2)),
    )
    return [
        title,
        names,
        ms,
        ident(gid) if len(gid) == 16 else "",
        album,
        isrc,
        named(get(who, 2)),
        ident(get(who, 1)) if who else "",
        copy,
        heat >> 1 if isinstance(heat, int) else 0,
        "|".join((" %s " % fold(title), " %s " % folded(names), " %s " % folded(album))),
        {named(get(a, 2)): ident(get(a, 1)) for a in artists[1:]},
    ]


KINDS = {2: "single", 3: "compilation", 4: "EP"}  # spotify.metadata.Album.Type; 1 is an album


def album(v):  # a spotify.metadata.Album record -> (kind, its track ids in order)
    f = fields(get(fields(get(fields(v), 2)), 2))
    ids = [track_id(get(fields(t), 1)) for n, disc in f if n == 11 for m, t in fields(disc) if m == 3]
    return KINDS.get(get(f, 4, 1), "album"), ids


def items(v):
    return [get(fields(i), 1).decode() for n, i in fields(get(fields(v), 5)) if n == 3]


def build(db):  # -> sidebar rows, saved albums, tracks
    tracks, lists, liked, root, user, saved = {}, {}, [], [], None, []
    for k, v in db.items():
        try:
            m = TRACK.match(k)
            if m:
                t = v  # decoded by scan()
                if t[0]:
                    tracks[m[1].decode()] = t
            elif k.startswith(b"!col#col.trk#"):
                f = fields(v)
                i = get(f, 1).decode()[-22:]
                liked.append((get(f, 9, 0), i))
                tracks.setdefault(
                    i,
                    [
                        text(get(f, 2)),
                        text(get(f, 8)),
                        0,
                        get(f, 3).decode()[-22:],
                        text(get(f, 4)),
                        "",
                        text(get(f, 8)),
                        get(f, 7).decode()[-22:],
                        "",
                        0,
                        words(text(get(f, 2)), text(get(f, 8)), text(get(f, 4))),
                        {},
                    ],
                )
            elif k.startswith(SAVED):
                f = fields(v)
                rec = db.get(ALBUM + k[len(SAVED) :])
                kind, ids = album(rec) if rec else ("album", [])  # no record: the pane asks the web
                saved.append(
                    (
                        get(f, 6, 0),  # when you saved it
                        dict(
                            kind="album",
                            name=text(get(f, 2)) or "Untitled",
                            artist=text(get(f, 5)),
                            uri=get(f, 1).decode(),
                            ids=ids,
                            type=kind,
                        ),
                    )
                )
            elif k.startswith(b"!pl#slc#") and b":rootlist" in k:
                user = re.search(rb"spotify:user:(.+?):rootlist", k)[1].decode()
                root = items(v)
            elif k.startswith(b"!pl#slc#"):
                m = re.search(rb"spotify:playlist:[0-9A-Za-z]{22}", k)
                if m:
                    lists[m[0].decode()] = (
                        text(get(fields(get(fields(v), 3)), 1)),
                        [u[-22:] for u in items(v) if u.startswith("spotify:track:")],
                    )
        except (ValueError, IndexError, TypeError, AttributeError):
            continue
    rows, depth = [], 0  # sidebar order: {kind, name, depth, uri, ids}
    for u in root:
        if u.startswith("spotify:start-group:"):
            rows.append(
                dict(
                    kind="folder",
                    name=text(urllib.parse.unquote_plus(u.split(":", 3)[3]).encode()),
                    depth=depth,
                )
            )
            depth += 1
        elif u.startswith("spotify:end-group:"):
            depth = max(0, depth - 1)
        elif u in lists:
            rows.append(
                dict(kind="playlist", name=lists[u][0] or "Untitled", depth=depth, uri=u, ids=lists[u][1])
            )
        elif u.startswith("spotify:playlist:"):
            rows.append(dict(kind="playlist", name="", depth=depth, uri=u, ids=[]))
    if liked:
        rows.insert(
            0,
            dict(
                kind="playlist",
                name="Liked Songs",
                depth=0,
                ids=[i for _, i in sorted(liked, reverse=True)],
                uri=f"spotify:user:{user}:collection" if user else "spotify:collection",
            ),
        )
    albums = [a for _, a in sorted(saved, key=lambda s: -s[0])]  # the newest first
    return rows, albums, tracks


# The result, library.jsonl: a line with the playlists and saved albums, then the tracks, 500 to a line.
# library.stamp says what it was made from.
FORMAT = 5  # raise when the saved records change
FULL = 15 * 60  # seconds; in between, new songs in playlists are enough reason to read it all


def fingerprint(d):  # LevelDB files never change once written, only the log grows
    out = [d]
    for path in sorted(glob.glob(d + "/*.ldb") + glob.glob(d + "/*.log")):
        try:
            st = os.stat(path)
            out.append("%s %d %d" % (os.path.basename(path), st.st_size, st.st_mtime_ns))
        except OSError:
            pass
    return hashlib.sha1("\n".join(out).encode()).hexdigest()


def saved():  # -> (stamp, head line, track lines) of the last run
    try:
        stamp = json.loads(load_text("library.stamp"))
        if stamp["format"] != FORMAT:
            raise ValueError
        head, _, rest = load_text("library.jsonl").partition("\n")
        return stamp, json.loads(head), rest
    except (ValueError, KeyError, TypeError):
        return None, None, ""


def ids_in(rows):
    return {i for r in rows for i in r.get("ids", ())}


def main():
    os.nice(10)
    gc.disable()  # see scan()
    d = database()
    if not d:
        sys.exit("Spotify database not found")
    mark = fingerprint(d)
    try:
        stamp = json.loads(load_text("library.stamp"))
    except ValueError:
        stamp = None
    if (
        isinstance(stamp, dict)
        and (stamp.get("format"), stamp.get("mark")) == (FORMAT, mark)
        and os.path.exists(cache_path("library.jsonl"))
    ):
        return
    pool = None
    try:
        if workers() > 1:  # fresh processes everywhere, as macOS has them: none inherits a thread
            pool = concurrent.futures.ProcessPoolExecutor(workers(), multiprocessing.get_context("spawn"))
        update(d, mark, pool)
    except (OSError, concurrent.futures.BrokenExecutor):  # no other processes to be had here: one will do
        update(d, mark, None)
    finally:
        if pool:
            pool.shutdown()


def update(d, mark, pool):
    stamp, head, rest = saved()
    full = time.time()
    if stamp and 0 <= time.time() - stamp["full"] < FULL:  # the quick way: only the playlists and albums
        rows, albums, _ = build(read(d, LISTS, pool))
        if (rows or albums) and not ids_in(rows + albums) - ids_in(head["rows"] + head["albums"]):
            full = stamp["full"]
        else:
            rest = ""
    else:
        rest = ""
    if not rest:
        rows, albums, tracks = build(read(d, pool=pool))
        if not rows and not albums and not tracks:
            sys.exit("nothing readable in the Spotify database")
        order = sorted(tracks)
        rest = "\n".join(
            json.dumps({i: tracks[i] for i in order[n : n + 500]}) for n in range(0, len(order), 500)
        )
    new = dict(tag=hashlib.sha1(rest.encode()).hexdigest(), rows=rows, albums=albums)
    if new != head and not save_text("library.jsonl", json.dumps(new) + "\n" + rest + "\n"):
        sys.exit("could not save the library")
    save_text("library.stamp", json.dumps(dict(format=FORMAT, mark=mark, full=full)))


if __name__ == "__main__":
    main()
