"""Cover art and lyrics."""

import base64
import fcntl
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import urllib.error
from bisect import bisect_right

from .common import AGENT, MAC, background, cell, clean, debug, fetch, wrap
from .theme import B, R, bg, fg, hues, theme

try:
    import PIL.Image
except ImportError:
    PIL = None


# ---- pictures ----
def reader():  # what reads pictures, for --check
    if PIL:
        return "Pillow " + PIL.__version__
    return "sips" if MAC and shutil.which("sips") else None


def convert(raw, kind, size=None):
    """The picture as a PNG or BMP, at another size if given: with Pillow, or the sips of macOS."""
    if PIL:
        im, out = PIL.Image.open(io.BytesIO(raw)).convert("RGB"), io.BytesIO()
        im.resize(size or im.size, PIL.Image.LANCZOS).save(out, kind, compress_level=1)
        return out.getvalue()
    with tempfile.TemporaryDirectory(prefix="nowplaying-") as d:
        src, out = os.path.join(d, "in"), os.path.join(d, "out")
        with open(src, "wb") as f:
            f.write(raw)
        resize = ["-z", str(size[1]), str(size[0])] if size else []
        subprocess.run(
            ["sips", "-s", "format", kind, *resize, src, "--out", out],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=True,
        )
        with open(out, "rb") as f:
            return f.read()


def pixels(bmp):
    """A BMP of 24 or 32 bits a pixel as rows of (r, g, b), the top one first."""
    start, _, w, h, _, bits = struct.unpack_from("<IIiiHH", bmp, 10)
    step = bits // 8
    stride = (w * step + 3) & ~3
    rows = []
    for at in range(start, start + abs(h) * stride, stride):
        rows.append([(bmp[i + 2], bmp[i + 1], bmp[i]) for i in range(at, at + w * step, step)])
    return rows if h < 0 else rows[::-1]


def load(url):  # -> the picture as it came, its width and height, and its main colours
    raw = fetch(url)
    w, h = struct.unpack_from("<ii", convert(raw, "bmp"), 18)
    return raw, w, abs(h), hues(pixels(convert(raw, "bmp", (48, 48))))


def render(cover, cols, rows, sharp):
    """The picture as large as it fits: (columns, rows, PNG in base64) if sharp, else lines of blocks."""
    raw, w, h, _ = cover
    cw, ch = cell_size()
    scale = min(cols * cw / w, rows * ch / h)
    c, r = max(1, round(w * scale / cw)), max(1, round(h * scale / ch))
    if sharp:
        return c, r, base64.b64encode(convert(raw, "png", (c * cw, r * ch))).decode()
    px = pixels(convert(raw, "bmp", (c, 2 * r)))
    left, above = (cols - c) // 2, (rows - r) // 2
    lines = [" " * cols] * rows
    for y in range(r):
        blocks = "".join(fg(top) + bg(bottom) + "▀" for top, bottom in zip(px[2 * y], px[2 * y + 1]))
        lines[above + y] = " " * left + blocks + R + " " * (cols - c - left)
    return lines


def cell_size():  # pixels per character cell
    try:
        rows, cols, x, y = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
        if x and y:
            return x // cols, y // rows
    except (OSError, ZeroDivisionError):
        pass
    return 10, 21


def graphics():  # does the terminal have kitty's graphics protocol
    e = os.environ
    if e.get("ZELLIJ") or e.get("TMUX"):
        return False
    return bool(
        e.get("KONSOLE_VERSION")
        or e.get("KITTY_WINDOW_ID")
        or "kitty" in e.get("TERM", "")
        or e.get("TERM_PROGRAM", "").lower() in ("ghostty", "wezterm")
    )


class Cover:
    """The current song's cover, loaded and scaled in threads: its colours are for the theme, and the picture
    is shown with the kitty graphics protocol, or else as coloured half blocks."""

    IDS = 7301, 7302  # the new picture goes up before the old one is taken down

    def __init__(self):
        self.sharp, self.able = graphics(), bool(reader())
        self.made, self.failed, self.busy = {}, {}, set()
        self.wiped()

    def make(self, key, job, *args):  # -> what job(*args) gives; None while a thread is at it, or it failed
        resting = time.monotonic() - self.failed.get(key, -99) < 30
        if key not in self.made and key not in self.busy and not resting:
            self.busy.add(key)
            background(self.work, key, job, args)
        return self.made.get(key)

    def work(self, key, job, args):
        try:
            made = job(*args)
            while len(self.made) > 15:
                del self.made[next(iter(self.made))]
            self.made[key] = made
        except Exception:
            debug("the cover")
            self.failed[key] = time.monotonic()
        self.busy.discard(key)

    def load(self, url):
        return self.make(url, load, url) if url and self.able else None

    def colours(self, url):  # its main ones: [] if there are none, None while it loads
        cover = self.load(url)
        return cover[3] if cover else None if url in self.busy else []

    def picture(self, url, cols, rows):
        cover = self.load(url)
        key = url, cols, rows, cell_size()
        return cover and self.make(key, render, cover, cols, rows, self.sharp)

    def blocks(self, url, cols, rows):
        return self.picture(url, cols, rows) or [" " * cols] * rows

    def sync(self, url, col, row, cols, rows):  # sharp: have the screen show it, centred in this area
        want = url, col, row, cols, rows
        if want == self.shown:
            return
        got = self.picture(url, cols, rows)
        if not got:
            if not self.busy:  # else the last one stays up while this one loads
                self.clear()
            return
        c, r, data = got
        new = self.IDS[self.live == self.IDS[0]]
        out = f"\x1b[{row + (rows - r) // 2};{col + (cols - c) // 2}H"
        head = f"a=T,f=100,i={new},p=1,q=2,C=1,c={c},r={r},"
        for i in range(0, len(data), 4096):
            out += f"\x1b_G{head}m={int(i + 4096 < len(data))};{data[i : i + 4096]}\x1b\\"
            head = ""
        sys.stdout.write(out)
        self.clear()
        sys.stdout.flush()
        self.shown, self.live = want, new

    def clear(self):
        if self.live:
            sys.stdout.write(f"\x1b_Ga=d,d=i,i={self.live},q=2\x1b\\")
        self.wiped()

    def wiped(self):  # the screen was cleared, and the picture with it
        self.shown = self.live = None


# ---- lyrics, from lrclib.net: a free public database ----
STAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


def parse(record):  # -> (times or None, lines), or None if it has neither
    timed = []
    for line in (record.get("syncedLyrics") or "").splitlines():
        text = clean(STAMP.sub("", line)).strip()
        timed += [(int(m) * 60 + float(s), text) for m, s in STAMP.findall(line)]
    if timed:
        timed.sort(key=lambda t: t[0])
        return tuple(zip(*timed))
    plain = record.get("plainLyrics")
    return (None, [clean(line).strip() for line in plain.splitlines()]) if plain else None


def look_up(title, artist, album, secs):  # -> what parse() gives, or a message
    def ask(path, **query):
        return json.loads(fetch("https://lrclib.net/api/" + path, AGENT, **query))

    got = None
    if secs:  # it answers 400 without a length
        try:
            got = ask("get", track_name=title, artist_name=artist, album_name=album, duration=secs)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    if got and got.get("instrumental"):
        return "Instrumental"
    found = [got] if got else []
    if not got or not got.get("syncedLyrics"):  # another release of the song, as long, may have them
        for other in ask("search", track_name=title, artist_name=artist):
            if not secs or abs((other.get("duration") or 0) - secs) <= 3:
                found.append(other)
    best = max(found, key=lambda record: bool(record.get("syncedLyrics")), default={})
    return parse(best) or "No lyrics for this track"


class Lyrics:
    def __init__(self):
        self.store = {}  # song -> what look_up() gave
        self.again = {}  # song -> when to look it up (again)
        self.song = None
        self.scroll = 0  # only for lyrics without times

    def track(self, *song):  # title, artist, album, seconds
        if song != self.song:
            self.song, self.scroll = song, 0
        if song[0] and time.monotonic() >= self.again.get(song, 0):
            self.again[song] = float("inf")
            self.store[song] = "Finding lyrics…"
            background(self.load, song)

    def load(self, song):
        try:
            self.store[song] = look_up(*song)
        except Exception as e:
            debug("lyrics")
            if 400 <= getattr(e, "code", 0) < 500 and e.code != 429:  # it won't have this question
                self.store[song] = "No lyrics for this track"
            else:
                self.store[song] = "Could not reach lrclib.net"
                self.again[song] = time.monotonic() + 20

    def move(self, d):
        self.scroll += d

    def draw(self, w, h, secs):  # -> h lines of w cells
        got = self.store.get(self.song, "Nothing playing")
        blank = [(-2, "")] * h  # (number of the line of lyrics, text)
        if isinstance(got, str):
            out = [" " * w] * h
            out[(h - 1) // 2] = theme.dim + cell(got.center(w), w) + R
            return out
        times, lines = got
        rows = [(n, part) for n, line in enumerate(lines) for part in wrap(line or "♪" * bool(times), w)]
        now = bisect_right(times, secs + 0.15) - 1 if times else -1
        if times:
            top = next((at for at, (n, _) in enumerate(rows) if n == now), 0) - h // 2
        else:
            self.scroll = top = max(0, min(self.scroll, len(rows) - h))
        return [
            (theme.accent + B if n == now else theme.text if n > now else theme.dim) + cell(part, w) + R
            for n, part in (blank + rows + blank)[top + h : top + 2 * h]
        ]
