"""A made-up library, stored as the Spotify app does it: protobuf records in a LevelDB."""

import os
import struct
import subprocess
import sys

from nowplaying import spotify_db
from nowplaying.common import norm
from nowplaying.protobuf import BASE62
from nowplaying.search import ROOT

from . import tid

MIX, Y24, Y99, LAST = (f"spotify:playlist:{tid(n)}" for n in ("mix", "y24", "y99", "last"))
QUIET, FAR = (f"spotify:album:{tid(n)}" for n in ("quiet", "far"))
LIKED, LIKES = "spotify:user:me:collection", "spotify:playlist:" + tid("likes")
PREFIXES = {decode.__name__: prefix for prefix, decode in spotify_db.KINDS.items()}


def number(n):
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


def record(*fields):  # of (number, value)
    out = b""
    for n, v in fields:
        if isinstance(v, int):
            out += number(n << 3) + number(v)
        else:
            v = v.encode() if isinstance(v, str) else v
            out += number(n << 3 | 2) + number(len(v)) + v
    return out


def key(kind, uri):
    return PREFIXES[kind] + number(len(uri)) + uri.encode() + b"#"


def gid(id_):  # an id as the records have it
    n = 0
    for c in id_:
        n = 62 * n + BASE62.index(c)
    return n.to_bytes(16, "big")


def song(n, name, *artists, album="LP", heat=0, copy=""):  # copy: see spotify_db.track()
    people = [record((1, gid(tid(norm(a)))), (2, a)) for a in artists]
    disc = record((1, gid(tid("al" + norm(album)))), (2, album), (3, people[0]))
    limits = [(11, "")] if copy == "none" else [(11, ""), (13, record((1, gid(copy))))] if copy else []
    about = (2, name), (3, disc), *((4, p) for p in people), (7, 2000), (8, 2 * heat), *limits
    return {key("track", "spotify:track:" + tid(n)): record((2, record((2, record(*about)))))}


def playlist(uri, name, *inside):
    items = [(3, record((1, x if isinstance(x, str) else "spotify:track:" + tid(x)))) for x in inside]
    return {key("playlist", uri): record((3, record((1, name))), (5, record(*items)))}


def album(uri, name, artist, when, *songs):
    out = {key("saved", uri): record((1, uri), (2, name), (5, artist), (6, when))}
    if songs:
        disc = record((1, 1), *((3, record((1, gid(tid(n))))) for n in songs))
        out[key("album", uri)] = record((2, record((2, record((2, name), (4, 4), (11, disc))))))
    return out


def liked(n, name, artist, when):
    uri, about = "spotify:track:" + tid(n), [(2, name), (4, "LP"), (8, artist), (9, when)]
    links = (3, "spotify:album:" + tid("allp")), (10, "spotify:artist:" + tid(norm(artist)))
    return {key("liked", uri): record((1, uri), *about, *links)}


def likes(*songs):  # (song, when) of each: Liked Songs as Spotify 1.3 has them
    dates = [(n, record((2, when * 1000))) for n, when in songs]
    items = [(3, record((1, "spotify:track:" + tid(n)), (2, date))) for n, date in dates]
    about = record((1, "Liked Songs"), (11, "liked-songs"))
    return {key("playlist", LIKES): record((3, about), (5, record(*items)))}


def log(seq, puts):  # one batch, in two pieces. None deletes
    batch = struct.pack("<QI", seq, len(puts))
    for k, v in puts.items():
        batch += bytes([v is not None]) + number(len(k)) + k
        batch += b"" if v is None else number(len(v)) + v
    pieces = (2, batch[:50]), (4, batch[50:])
    return b"".join(struct.pack("<IHB", 0, len(piece), kind) + piece for kind, piece in pieces)


def table(seq, puts):  # a block of records, the index of blocks, and where that is
    def block(entries):
        body = b"".join(b"\0" + number(len(k)) + number(len(v)) + k + v for k, v in entries)
        return body + struct.pack("<II", 0, 1)

    data = [(k + struct.pack("<Q", seq << 8 | (v is not None)), v or b"") for k, v in sorted(puts.items())]
    body = block(data)
    index = block([(data[-1][0], b"\0" + number(len(body)))])
    where = b"\0\0" + number(len(body) + 5) + number(len(index))
    return body + bytes(5) + index + bytes(5) + where.ljust(48, b"\0")


def folder():
    path = spotify_db.spotify_dirs()[0] + "/Users/me-user/primary.ldb"
    os.makedirs(path, exist_ok=True)
    return path


def save(name, data):
    with open(os.path.join(folder(), name), "wb") as f:
        f.write(data)


def save_library():
    group = "spotify:start-group:{0}:{0}", "spotify:end-group:{0}"
    years, old = ([x.format(name) for x in group] for name in ("years", "old"))
    puts = {
        **playlist("spotify:user:me:rootlist", "", MIX, years[0], Y24, old[0], Y99, old[1], years[1], LAST),
        **playlist(MIX, "Mix", *range(1, 10)),
        **playlist(Y24, "2024", 1, 2),
        **playlist(Y99, "1999", 1),
        **playlist(LAST, "Last"),
        **album(QUIET, "Quiet", "Band", 200, 5, 6, 7),
        **album(FAR, "Far", "Other", 100),
        **liked(77, "Rare", "Band", 100),
        **song(200, "Halo", "Beyoncé", album="I Am", heat=80),
        **song(201, "Hoppípolla", "Sigur Rós", album="Takk...", heat=60),
        **song(202, "99 Problems", "JAŸ-Z", album="Black", heat=70),
        **song(203, "Haze Jay", "Massive Attack", "Sarah Jay"),
        **song(204, "Lost One", "JAŸ-Z", album="Gone", copy="none"),
        **song(205, "Creep", "Radiohead", album="Pablo", heat=90),
        **song(206, "Don't", "Someone", "JAŸ-Z"),
    }
    for n in range(1, 10):
        puts.update(song(n, f"Song {n}", "Band", copy={1: "none", 3: "none", 4: tid(44)}.get(n, "")))
    for when, n in enumerate((8, 6, 1, 5), 200):
        puts.update(liked(n, f"Song {n}", "Band", when))
    save("000001.ldb", table(1, puts))


def read():  # as the program does it
    command = [sys.executable, "-W", "error::DeprecationWarning", "-m", "nowplaying.spotify_db"]
    subprocess.run(command, cwd=ROOT, check=True)
