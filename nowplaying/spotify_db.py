"""Reads the Spotify app's own local database (never writes to it) and saves what nowplaying's library needs:
playlists in sidebar order with folders, Liked Songs, and title / artist / length / album of every track it knows.
Only library records are read: no login or token.
It runs as a separate process (python -m nowplaying.spotify_db), so the pane never stalls.
"""

import glob
import hashlib
import json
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
def unsnappy(b):
    _, i = varint(b, 0)
    o = bytearray()
    while i < len(b):
        t = b[i]
        i += 1
        k = t & 3
        if k == 0:
            n = t >> 2
            if n >= 60:
                x = n - 59
                n = int.from_bytes(b[i : i + x], "little")
                i += x
            o += b[i : i + n + 1]
            i += n + 1
            continue
        if k == 1:
            n = ((t >> 2) & 7) + 4
            off = ((t >> 5) << 8) | b[i]
            i += 1
        else:
            x = 2 if k == 2 else 4
            n = (t >> 2) + 1
            off = int.from_bytes(b[i : i + x], "little")
            i += x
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


def table(f, prefixes=(b"",)):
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
        if not any(low[: len(p)] <= p <= high or high.startswith(p) for p in prefixes):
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


LISTS = b"!pl#slc#", b"!pl#attr#", b"!col#col.trk#"
PREFIXES = *LISTS, b"!xmeta#cache#\x01\x2a#"
TRACK = re.compile(rb"!xmeta#cache#\x01\x2a#.spotify:track:([0-9A-Za-z]{22})", re.S)


def load(d, lists_only=False):
    best = {}
    prefixes = LISTS if lists_only else PREFIXES

    def wanted(k):
        return k.startswith(LISTS) or (not lists_only and TRACK.match(k))

    for path in glob.glob(d + "/*.ldb") + glob.glob(d + "/*.log"):
        try:
            with open(path, "rb") as f:
                raw = f.read()
            for k, seq, kind, v in table(raw, prefixes) if path.endswith(".ldb") else log(raw):
                if wanted(k) and (k not in best or best[k][0] < seq):
                    best[k] = (seq, kind, v)
        except (OSError, ValueError, IndexError, struct.error, zlib.error):
            pass  # compacted away, or half written
    return {k: v for k, (_, kind, v) in best.items() if kind}


# ---- records ----
def text(v):
    return clean(v.decode(errors="replace")).strip()


def get(fs, n, default=b""):
    return next((v for k, v in fs if k == n), default)


def words(*parts):
    return "|".join(" %s " % fold(p) for p in parts)  # ' title | artists | album '


def track(v):
    """A spotify.metadata.Track record as [title, artists, ms, album id, album, isrc, first artist, its id, copy,
    popularity, search text, {other artist: id}].

    copy: "" = plays as it is, an id = Spotify plays that copy of the song instead, "none" = not available here."""
    f = fields(get(fields(get(fields(v), 2)), 2))
    al = fields(get(f, 3))
    gid = get(al, 1)
    ms = get(f, 7, 0)
    ms = (ms >> 1) ^ -(ms & 1) if isinstance(ms, int) else 0  # zigzag
    isrc = next(
        (get(e, 2).decode() for e in (fields(x) for n, x in f if n == 10) if get(e, 1) == b"isrc"), ""
    )
    who = fields(get(f, 4))
    copy = ""
    if not any(n == 12 for n, _ in f) and any(n == 11 for n, _ in f):  # no audio files, and a restriction
        other = get(fields(get(f, 13)), 1)
        copy = track_id(other) if len(other) == 16 else "none"
    title, names, album, heat = (
        text(get(f, 2)),
        ", ".join(text(get(fields(a), 2)) for n, a in f if n == 4),
        text(get(al, 2)),
        get(f, 8, 0),
    )
    return [
        title,
        names,
        ms,
        track_id(gid) if len(gid) == 16 else "",
        album,
        isrc,
        text(get(who, 2)),
        track_id(get(who, 1)) if who else "",
        copy,
        heat >> 1 if isinstance(heat, int) else 0,
        words(title, names, album),
        {text(get(a, 2)): track_id(get(a, 1)) for a in [fields(a) for n, a in f if n == 4][1:]},
    ]


def items(v):
    return [get(fields(i), 1).decode() for n, i in fields(get(fields(v), 5)) if n == 3]


def build(db):  # -> sidebar rows, tracks
    tracks, lists, liked, root, user = {}, {}, [], [], None
    for k, v in db.items():
        try:
            m = TRACK.match(k)
            if m:
                t = track(v)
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
    return rows, tracks


# The result, library.jsonl: a line with the playlists, then the tracks, 500 to a line.
# library.stamp says what it was made from.
FORMAT = 4  # raise when the saved records change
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
    stamp, head, rest = saved()
    full = time.time()
    if stamp and 0 <= time.time() - stamp["full"] < FULL:  # the quick way: only the playlists
        rows, _ = build(load(d, True))
        if rows and not ids_in(rows) - ids_in(head["rows"]):
            full = stamp["full"]
        else:
            rest = ""
    else:
        rest = ""
    if not rest:
        rows, tracks = build(load(d))
        if not rows and not tracks:
            sys.exit("nothing readable in the Spotify database")
        order = sorted(tracks)
        rest = "\n".join(
            json.dumps({i: tracks[i] for i in order[n : n + 500]}) for n in range(0, len(order), 500)
        )
    new = dict(tag=hashlib.sha1(rest.encode()).hexdigest(), rows=rows)
    if new != head and not save_text("library.jsonl", json.dumps(new) + "\n" + rest + "\n"):
        sys.exit("could not save the library")
    save_text("library.stamp", json.dumps(dict(format=FORMAT, mark=mark, full=full)))


if __name__ == "__main__":
    main()
