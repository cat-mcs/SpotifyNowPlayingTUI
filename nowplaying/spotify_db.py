"""Copies what the library needs from the Spotify app's own database (which it never writes to) into one of
ours: your playlists, folders, Liked Songs and saved albums, and every song the app has seen. It reads no
login or token.

It runs as a process of its own (python -m nowplaying.spotify_db), so that the pane never stalls. The app's
database is a LevelDB: many files, none of which changes once it is written, and a log that grows. So only new
files are read: all of them the first time, one or two later on.
"""

import collections
import contextlib
import functools
import glob
import json
import mmap
import multiprocessing
import os
import sqlite3
import struct
import sys
import urllib.parse
import zlib

from .common import MAC, cache_path, clean, fold
from .protobuf import fields, get, track_id, varint

LIBRARY = cache_path("library.db")
FORMAT = 7  # raise it when the tables change, or what goes into them
TABLES = f"""
CREATE TABLE files (name PRIMARY KEY);
CREATE TABLE lists (kind, uri, seq, file, value, PRIMARY KEY (kind, uri, seq, file)) WITHOUT ROWID;
CREATE TABLE tracks (id PRIMARY KEY, seq, name, artist, ms, album, copy, artist_id, isrc, heat, text);
CREATE TABLE albums (id PRIMARY KEY, name, artist, artist_id, text);
CREATE TABLE artists (id PRIMARY KEY, name, text);
CREATE TABLE sidebar (rows, albums);
CREATE TABLE mine (id PRIMARY KEY);
CREATE INDEX by_isrc ON tracks (isrc);
CREATE INDEX by_artist ON tracks (artist_id);
CREATE INDEX by_album ON tracks (album);
CREATE INDEX by_name ON artists (text);
PRAGMA user_version = {FORMAT};
"""


def spotify_dirs():
    """Where the app keeps its files: from the distribution's package, Flatpak, Snap or macOS."""
    home = os.path.expanduser("~")
    if MAC:
        return [home + "/Library/Application Support/Spotify/PersistentCache"]
    return [
        (os.environ.get("XDG_CACHE_HOME") or home + "/.cache") + "/spotify",
        home + "/.var/app/com.spotify.Client/cache/spotify",
        home + "/snap/spotify/common/.cache/spotify",
    ]


def database():
    found = [d for p in spotify_dirs() for d in glob.glob(p + "/Users/*-user/primary.ldb")]
    return max(found, key=os.path.getmtime, default=None)


# ---- LevelDB: https://github.com/google/leveldb/blob/main/doc/table_format.md and log_format.md ----
def unsnappy(b):  # plain indexing: a fifth of the first read is spent here
    _, i = varint(b, 0)
    out, end = bytearray(), len(b)
    while i < end:
        tag = b[i]
        kind, n = tag & 3, (tag >> 2) + 1
        if kind == 2:  # a copy of n bytes that came before
            back = b[i + 1] | b[i + 2] << 8
            i += 3
        elif kind == 1:
            n = (tag >> 2 & 7) + 4
            back = tag >> 5 << 8 | b[i + 1]
            i += 2
        elif kind == 3:
            back = int.from_bytes(b[i + 1 : i + 5], "little")
            i += 5
        else:  # n bytes as they are
            i += 1
            if n > 60:
                size = n - 60
                n = int.from_bytes(b[i : i + size], "little") + 1
                i += size
            out += b[i : i + n]
            i += n
            continue
        at = len(out) - back
        if back <= 0 or at < 0:
            raise ValueError("bad copy")
        out += out[at : at + n] if back >= n else (out[at:] * (n // back + 1))[:n]
    return bytes(out)


UNPACK = {0: bytes, 1: unsnappy, 2: zlib.decompress, 4: lambda b: zlib.decompress(b, -15)}


def block(f, handle):  # -> (key, value) of each entry in the block that this handle points to
    at, i = varint(handle, 0)
    size, _ = varint(handle, i)
    b = UNPACK[f[at + size]](f[at : at + size])
    end = len(b) - 4 - 4 * struct.unpack("<I", b[-4:])[0]
    i, key = 0, b""
    while i < end:
        shared, i = varint(b, i)
        rest, i = varint(b, i)
        size, i = varint(b, i)
        key = key[:shared] + b[i : i + rest]
        i += rest
        yield key, b[i : i + size]
        i += size


def table(f, prefixes):  # -> (key, sequence number, is it there or was it deleted, value)
    _, i = varint(f[-48:], 0)
    _, i = varint(f[-48:], i)
    before = b""
    for last, handle in block(f, f[-48 + i :]):  # the index: the last key of each block, and where that is
        last = last[:-8]
        if any(p <= last and before[: len(p)] <= p for p in prefixes):  # few blocks have anything for us
            for key, value in block(f, handle):
                number = int.from_bytes(key[-8:], "little")
                yield key[:-8], number >> 8, number & 1, value
        before = last


def log(f):
    i, record = 0, b""
    while i + 7 <= len(f):
        left = 32768 - i % 32768
        _, size, kind = struct.unpack("<IHB", f[i : i + 7])
        if left < 7 or kind == 0:  # the rest of this page is empty
            i += left
            continue
        record = (record if kind in (3, 4) else b"") + f[i + 7 : i + 7 + size]
        i += 7 + size
        if kind in (1, 4):  # whole, or the last piece
            seq, count = struct.unpack("<QI", record[:12])
            at = 12
            for n in range(count):
                there = record[at]
                size, at = varint(record, at + 1)
                key, value = record[at : at + size], b""
                at += size
                if there:
                    size, at = varint(record, at)
                    value = record[at : at + size]
                    at += size
                yield key, seq + n, there, value


# ---- Spotify's records, which are protobuf ----
def text(v):
    return clean(v.decode(errors="replace")).strip()


folded = functools.lru_cache(1 << 16)(fold)


@functools.lru_cache(1 << 16)  # artists and albums come back song after song
def named(v):  # -> (id, name) of an artist or album
    f = dict(fields(v))
    return track_id(f[1]) if 1 in f else "", text(f.get(2, b""))


@functools.lru_cache(1 << 14)
def disc(v):  # -> a row for the albums table. text: what the search looks through
    (id_, name), artists = named(v), [named(x) for n, x in fields(v) if n == 3]
    artist = ", ".join(name for _, name in artists)
    return id_, name, artist, artists[0][0] if artists else "", f" {folded(name)} | {folded(artist)} "


def track(v):
    """A spotify.metadata.Track -> its artists, its album, and what the tracks table has from name on. copy:
    '' = it plays, an id = Spotify plays that copy of the song instead, 'none' = it can't be played here."""
    f = collections.defaultdict(list)
    for n, x in fields(get(v, 2, 2)):
        f[n].append(x)
    name, artists, album = text(f[2][0]), [named(x) for x in f[4]], disc(f[3][0] if f[3] else b"")
    artist = ", ".join(name for _, name in artists)
    copy = ""
    if not f[12] and f[11]:  # no audio files, and a restriction
        copy = named(f[13][0])[0] if f[13] else "none"
    codes = [dict(fields(x)) for x in f[10]]
    isrc = next((c.get(2, b"") for c in codes if c.get(1) == b"isrc"), b"").decode()
    ms, heat = (f[n][0] >> 1 if f[n] else 0 for n in (7, 8))  # signed numbers are stored doubled
    row = name, artist, ms, album[0], copy, artists[0][0] if artists else "", isrc, heat
    return artists, album, (*row, f" {folded(name)} | {folded(artist)} / {folded(album[1])} ")


def playlist(v):  # -> name, and what is in it: ids of songs, addresses of the rest. Your sidebar is one too
    items = [get(x, 1).decode() for n, x in fields(get(v, 5)) if n == 3]
    return text(get(v, 3, 1)), [uri.replace("spotify:track:", "") for uri in items]


def likes(v):
    """Spotify 1.3 keeps Liked Songs as a playlist, which isn't in your sidebar, and plays them under its address
    -> when the last one was added, ids of all."""
    dates = [get(x, 2, 2, default=0) for n, x in fields(get(v, 5)) if n == 3]
    return max(dates) // 1000, [i for i in playlist(v)[1] if ":" not in i]


def album(v):  # a spotify.metadata.Album -> type, ids of its songs
    v = get(v, 2, 2)
    kind = {2: "single", 3: "compilation", 4: "EP"}.get(get(v, 4), "album")
    return kind, [track_id(get(x, 1)) for n, disc in fields(v) if n == 11 for m, x in fields(disc) if m == 3]


def liked(v):  # a liked song -> when, and a row for the tracks table, until the song's own record turns up
    name, album = text(get(v, 2)), text(get(v, 4))
    artist = ", ".join(text(x) for n, x in fields(v) if n == 8)
    album_id, artist_id = (get(v, n).decode()[-22:] for n in (3, 10))
    row = name, artist, 0, album_id, "", artist_id, "", 0
    return int(get(v, 9, default=0)), (*row, f" {folded(name)} | {folded(artist)} / {folded(album)} ")


def saved(v):  # -> when, name, artist
    return int(get(v, 6, default=0)), text(get(v, 2)), text(get(v, 5))


KINDS = {  # a key is one of these, the length of the address, the address and '#'
    b"!pl#slc#": playlist,
    b"!col#col.trk#": liked,
    b"!col#col.alb#": saved,
    b"!xmeta#cache#\x01\x29#": album,
    b"!xmeta#cache#\x01\x2a#": track,
}


def read(job):  # one file -> its name, and rows for lists, tracks, albums and artists
    name, path = job
    newest, prefixes = {}, tuple(KINDS)
    with contextlib.suppress(OSError, ValueError, IndexError, KeyError, struct.error, zlib.error):
        with open(path, "rb") as f:  # it may be half written, or gone by now
            whole = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            for key, seq, there, value in log(whole) if path.endswith(".log") else table(whole, prefixes):
                if key.startswith(prefixes) and newest.get(key, (-1,))[0] < seq:
                    newest[key] = seq, there, value
    lists, tracks, albums, artists = [], [], {}, {}
    for key, (seq, there, value) in newest.items():
        prefix = next(p for p in prefixes if key.startswith(p))
        decode, uri = KINDS[prefix], key[len(prefix) + 1 : -1].decode(errors="replace")
        kind = "sidebar" if uri.endswith(":rootlist") else decode.__name__
        if kind == "playlist" and not uri.startswith("spotify:playlist:"):
            continue
        try:
            if kind == "playlist" and get(value, 3, 11) == b"liked-songs":
                kind, decode = "likes", likes
            got = decode(value) if there else None
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            continue
        if kind == "track":
            if got and got[2][0]:
                if got[2][4] != "none":  # the search has no use for those that can't be heard here
                    artists.update(got[0])
                albums[got[1][0]] = got[1]
                tracks.append((uri[-22:], seq, *got[2]))
            continue
        if kind == "liked" and got:
            tracks.append((uri[-22:], 0, *got[1]))
            got = got[:1]
        lists.append((kind, uri, seq, name, got and json.dumps(got)))
    tracks.sort(key=lambda t: t[1], reverse=True)  # the song's own record before what liked() made of it
    people = [(id_, artist, f" {folded(artist) or artist} ") for id_, artist in artists.items()]
    return name, lists, tracks, list(albums.values()), people


# ---- our library ----
def files(folder):
    found = {}
    for path in glob.glob(folder + "/*.ldb") + glob.glob(folder + "/*.log"):
        with contextlib.suppress(OSError):
            st = os.stat(path)
            found[f"{os.path.basename(path)} {st.st_size} {st.st_mtime_ns}"] = path
    return found


def known(db):
    return {name for (name,) in db.execute("SELECT name FROM files")}


def start_over():
    for path in glob.glob(LIBRARY + "*"):
        os.unlink(path)
    db = sqlite3.connect(LIBRARY)
    db.executescript(TABLES)
    return db


def connect(folder):
    try:
        db = sqlite3.connect(LIBRARY)
        (version,) = db.execute("PRAGMA user_version").fetchone()
        if version == FORMAT and known(db) & files(folder).keys():
            return db
    except sqlite3.DatabaseError:
        pass
    return start_over()  # it is new, damaged, of another version, or made from another account's files


def add(db, name, lists, tracks, albums, artists):
    db.executemany("INSERT OR REPLACE INTO lists VALUES (?, ?, ?, ?, ?)", lists)
    db.executemany("DELETE FROM tracks WHERE id = ? AND seq < ?", [t[:2] for t in tracks])
    db.executemany("INSERT OR IGNORE INTO tracks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tracks)
    db.executemany("INSERT OR IGNORE INTO albums VALUES (?, ?, ?, ?, ?)", albums)
    db.executemany("INSERT OR IGNORE INTO artists VALUES (?, ?, ?)", artists)
    db.execute("INSERT OR IGNORE INTO files VALUES (?)", (name,))


def sidebar(db):  # -> the rows of the playlists tab, and your saved albums
    def newest(kind, uri):
        sql = "SELECT value FROM lists WHERE kind = ? AND uri = ? ORDER BY seq DESC"
        (value,) = db.execute(sql, (kind, uri)).fetchone() or (None,)
        return value and json.loads(value)

    def every(kind):  # the last added first
        uris = db.execute("SELECT DISTINCT uri FROM lists WHERE kind = ?", (kind,)).fetchall()
        return sorted(((got, uri) for (uri,) in uris if (got := newest(kind, uri))), reverse=True)

    rows, depth, user = [], 0, ""
    for (_, items), root in every("sidebar"):
        user = root.split(":")[2]
        for uri in items:
            if uri.startswith("spotify:start-group:"):
                name = clean(urllib.parse.unquote_plus(uri.split(":", 3)[3])).strip()
                rows.append(dict(kind="folder", name=name, depth=depth))
                depth += 1
            elif uri.startswith("spotify:end-group:"):
                depth = max(0, depth - 1)
            elif uri.startswith("spotify:playlist:"):
                name, songs = newest("playlist", uri) or ("", [])
                ids = [i for i in songs if ":" not in i]
                rows.append(dict(kind="playlist", name=name or "Untitled", depth=depth, uri=uri, ids=ids))
    (when, songs), alias = next(iter(every("likes")), ((0, []), ""))
    liked = every("liked")
    if liked and liked[0][0][0] > when:  # before 1.3. Later ones still have these, but don't add to them
        songs = [uri[-22:] for _, uri in liked]
    if songs:
        uri = f"spotify:user:{user}:collection" if user else "spotify:collection"
        rows.insert(0, dict(kind="playlist", name="Liked Songs", depth=0, uri=uri, ids=songs, alias=alias))
    albums = []
    for (_, name, artist), uri in every("saved"):
        kind, ids = newest("album", uri) or ("album", [])  # without a record, the pane asks the web
        albums.append(dict(kind="album", name=name or "Untitled", artist=artist, uri=uri, ids=ids, type=kind))
    return rows, albums


def update(db, folder):  # -> False if there was nothing new
    had, now = known(db), files(folder)
    if had == now.keys():
        return False
    new, gone = [job for job in now.items() if job[0] not in had], [(name,) for name in had - now.keys()]
    if len(new) > 8:
        with multiprocessing.Pool(min(8, (os.cpu_count() or 2) // 2 or 1)) as pool:
            for found in pool.imap_unordered(read, new):
                add(db, *found)
    else:
        for job in new:
            add(db, *read(job))
    db.executemany("DELETE FROM lists WHERE file = ?", gone)
    db.executemany("DELETE FROM files WHERE name = ?", gone)
    return True


def main():
    os.nice(10)
    os.umask(0o077)
    folder = database()
    if not folder:
        sys.exit("Spotify database not found")
    os.makedirs(os.path.dirname(LIBRARY), exist_ok=True)
    db = connect(folder)
    db.execute("PRAGMA synchronous = OFF")  # it can be made again, so there is no need to wait for the disk
    db.execute("PRAGMA cache_size = -256000")  # kB, so that the first read is written out once
    try:
        with db:  # all or nothing: the pane never sees a library that is half read
            changed = update(db, folder)
            while update(db, folder):  # Spotify moved things to new files meanwhile
                pass
            if changed:
                rows, albums = sidebar(db)
                mine = {i for row in rows + albums for i in row.get("ids", ())}
                db.execute("DELETE FROM sidebar")
                db.execute("INSERT INTO sidebar VALUES (?, ?)", (json.dumps(rows), json.dumps(albums)))
                db.execute("DELETE FROM mine")
                db.executemany("INSERT INTO mine VALUES (?)", [(i,) for i in mine])
    except sqlite3.OperationalError:
        raise  # busy, or the disk is full: next time
    except sqlite3.DatabaseError:
        start_over()  # damaged
        raise


if __name__ == "__main__":
    main()
