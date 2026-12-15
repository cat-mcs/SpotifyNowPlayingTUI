"""Cover art and lyrics for nowplaying. No login or API key.
- cover: the image link the player itself gives. Drawn with the kitty graphics protocol where the
  terminal has it (Konsole, kitty, Ghostty, WezTerm), otherwise as coloured half blocks. Pictures are read with
  Pillow, or on macOS without it, with the sips tool that comes with the system.
- lyrics: lrclib.net, a free public database. Only asked while the lyrics view is open.
"""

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
import threading
import time
import urllib.error
import urllib.parse
from bisect import bisect_right

from .common import AGENT, MAC, cell, clean, debug, fetch, wrap
from .theme import hues

try:
    from PIL import Image
except ImportError:
    Image = None


# ---- pictures: width, height, and the picture at another size as PNG or as rows of (r, g, b) ----
class Pillow:
    def __init__(self, raw):
        im = Image.open(io.BytesIO(raw))
        im.draft("RGB", (1000, 1000))
        self.im = im.convert("RGB")
        self.width, self.height = self.im.size

    def png(self, w, h):
        b = io.BytesIO()
        self.im.resize((w, h), Image.LANCZOS).save(b, "PNG", compress_level=1)
        return b.getvalue()

    def pixels(self, w, h):
        px = self.im.resize((w, h), Image.LANCZOS).load()
        return [[px[x, y] for x in range(w)] for y in range(h)]


class Sips:  # macOS without Pillow
    def __init__(self, raw):
        self.raw = raw
        got = self.run(["-g", "pixelWidth", "-g", "pixelHeight"])
        size = dict(re.findall(r"pixel(Width|Height): (\d+)", got.decode(errors="replace")))
        self.width, self.height = int(size["Width"]), int(size["Height"])

    def run(self, args, out=None):  # sips on a copy of the picture -> what it printed, or the file it made
        d = tempfile.mkdtemp(prefix="nowplaying-")
        try:
            src = os.path.join(d, "in")
            with open(src, "wb") as f:
                f.write(self.raw)
            dst = [os.path.join(d, "out")] if out else []
            got = subprocess.run(
                ["sips", *args, src, *(["--out"] + dst if dst else [])],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                check=True,
            ).stdout
            if not dst:
                return got
            with open(dst[0], "rb") as f:
                return f.read()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def png(self, w, h):
        return self.run(["-s", "format", "png", "-z", str(h), str(w)], out=True)

    def pixels(self, w, h):
        return bmp(self.run(["-s", "format", "bmp", "-z", str(h), str(w)], out=True))


def bmp(b):  # an uncompressed 24 or 32 bit BMP -> rows of (r, g, b), top first
    (start,) = struct.unpack_from("<I", b, 10)
    w, h, _, bits, packed = struct.unpack_from("<iiHHI", b, 18)
    if bits not in (24, 32) or packed not in (0, 3):
        raise ValueError("BMP kind")
    step = bits // 8
    stride = (w * step + 3) & ~3
    rows = []
    for y in range(abs(h)):
        at = start + y * stride
        rows.append([(b[i + 2], b[i + 1], b[i]) for i in range(at, at + w * step, step)])
    return rows if h < 0 else rows[::-1]


def reader():  # what reads pictures, for --check: "Pillow 11.0.0", "sips", or None if nothing can
    if Image:
        import PIL

        return "Pillow " + PIL.__version__
    return "sips" if MAC and shutil.which("sips") else None


def picture(raw):  # -> a picture, or None if there is nothing to read it with
    return Pillow(raw) if Image else Sips(raw) if reader() else None


def cell_size():  # pixels per character cell
    try:
        rows, cols, x, y = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
        if x and y:
            return x // cols, y // rows
    except (OSError, ZeroDivisionError):
        pass
    return 10, 21


def graphics():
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
    IDS = 7301, 7302  # the new picture goes up before the old one is taken down

    def __init__(self):
        self.sharp = graphics()
        self.able = bool(reader())
        self.images = {}
        self.busy = set()
        self.failed = {}
        self.shown = None
        self.live = None
        self.cache = {}
        self.ready = {}
        self.found = {}  # url -> the cover's main hues (theme.hues), read as it loads

    def tint(self, url):  # -> (known, hues): known is False while the cover loads; hues is [] without colour
        if not url or not self.able or url in self.failed:
            return True, []
        if url in self.found:
            return True, self.found[url]
        self.get(url)  # loads it, even where the picture is not shown
        return False, []

    def get(self, url):  # the image, or None while it loads / if there is none
        if not url or not self.able:
            return None
        if url in self.images:
            return self.images[url]
        if url not in self.busy and time.monotonic() - self.failed.get(url, -99) > 30:
            self.busy.add(url)
            threading.Thread(target=self.load, args=(url,), daemon=True).start()
        return None

    def load(self, url):
        try:
            if url.startswith("file://"):
                with open(urllib.parse.unquote(url[7:]), "rb") as f:
                    raw = f.read(20 << 20)
            elif url.startswith(("https://", "http://")):
                raw = fetch(url, 20 << 20)
            else:
                raise ValueError("unsupported link")
            im = picture(raw)
            if not im:
                raise ValueError("no way to read pictures")
            try:
                found = hues(im.pixels(48, 48))  # Pillow, or sips on macOS
            except Exception:
                debug("cover colours " + url)
                found = []
            while len(self.found) >= 64:
                self.found.pop(next(iter(self.found)))
            self.found[url] = found
            while len(self.images) >= 8:
                self.images.pop(next(iter(self.images)))
            self.images[url] = im
            self.failed.pop(url, None)
        except Exception:
            debug("cover " + url)
            self.failed[url] = time.monotonic()
        finally:
            self.busy.discard(url)

    def fit(self, im, cols, rows):  # largest size within cols x rows, shape kept -> (cols, rows)
        cw, ch = cell_size()
        s = min(cols * cw / im.width, rows * ch / im.height)
        return max(1, min(cols, round(im.width * s / cw))), max(1, min(rows, round(im.height * s / ch)))

    def encode(self, key):  # in a thread: 20-40 ms at full size
        im, (url, w, h) = self.images.get(key[0]), key
        try:
            data = base64.b64encode(im.png(w, h)).decode()
            while len(self.ready) >= 4:
                self.ready.pop(next(iter(self.ready)))
            self.ready[key] = data
        except Exception:
            debug("cover picture")
            self.failed[url] = time.monotonic()
        finally:
            self.busy.discard(key)

    def wiped(self):
        self.shown = self.live = None  # the screen was cleared, and the picture with it

    def drop(self, id_):
        return "\x1b_Ga=d,d=i,i=%d,q=2\x1b\\" % id_ if id_ else ""

    def sync(self, url, col, row, cols, rows):  # sharp mode: make the screen show this, centred in the area
        want = (url, col, row, cols, rows)
        if want == self.shown:
            return
        im = self.get(url) if cols > 0 and rows > 0 else None
        if not im:  # keep the last cover up while the next one loads
            if not url or url in self.failed:
                self.clear()
            return
        c, r = self.fit(im, cols, rows)
        w, h = cell_size()
        key = (url, c * w, r * h)
        data = self.ready.get(key)
        if not data:
            if key not in self.busy:
                self.busy.add(key)
                threading.Thread(target=self.encode, args=(key,), daemon=True).start()
            return
        new = self.IDS[self.live == self.IDS[0]]
        out = ["\x1b[%d;%dH" % (row + (rows - r) // 2, col + (cols - c) // 2)]
        for i in range(0, len(data), 4096):
            head = "a=T,f=100,i=%d,p=1,q=2,C=1,c=%d,r=%d," % (new, c, r) if i == 0 else ""
            out.append("\x1b_G%sm=%d;%s\x1b\\" % (head, i + 4096 < len(data), data[i : i + 4096]))
        sys.stdout.write("".join(out) + self.drop(self.live))
        sys.stdout.flush()
        self.shown, self.live = want, new

    def clear(self):
        if self.live:
            sys.stdout.write(self.drop(self.live))
            sys.stdout.flush()
        self.wiped()

    def blocks(self, url, cols, rows):  # other terminals: rows strings, each cols wide
        im = self.get(url)
        if not im:
            return [" " * cols] * rows
        key = (url, cols, rows)
        if key not in self.cache:
            c, r = self.fit(im, cols, rows)
            try:
                px = im.pixels(c, r * 2)
            except Exception:
                debug("cover blocks")
                return [" " * cols] * rows
            left = (cols - c) // 2
            pad = " " * left
            end = "\x1b[0m" + " " * (cols - c - left)
            body = [
                pad
                + "".join(
                    "\x1b[38;2;%d;%d;%dm\x1b[48;2;%d;%d;%dm▀" % (px[2 * y][x] + px[2 * y + 1][x])
                    for x in range(c)
                )
                + end
                for y in range(r)
            ]
            above = (rows - r) // 2
            blank = [" " * cols]
            self.cache = {key: blank * above + body + blank * (rows - r - above)}
        return self.cache[key]


STAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


def parse(d):  # lrclib record -> (times or None, lines)
    if d.get("syncedLyrics"):
        got = []
        for l in d["syncedLyrics"].splitlines():
            text = clean(STAMP.sub("", l)).strip()
            got += [(int(m) * 60 + float(s), text) for m, s in STAMP.findall(l)]
        if got:
            got.sort(key=lambda g: g[0])
            return [g[0] for g in got], [g[1] for g in got]
    if d.get("plainLyrics"):
        return None, [clean(l).strip() for l in d["plainLyrics"].splitlines()]
    return None


class Lyrics:
    def __init__(self):
        self.store = {}
        self.key = None
        self.off = 0

    def track(self, title, artist, album, secs):
        key = (title, artist, round(secs))
        if key != self.key:
            self.key = key
            self.off = 0
        if title and key not in self.store:
            self.store[key] = "Finding lyrics…"
            threading.Thread(target=self.load, args=(key, album), daemon=True).start()

    def load(self, key, album):
        title, artist, secs = key

        def ask(path, **q):
            return json.loads(
                fetch("https://lrclib.net/api/" + path + "?" + urllib.parse.urlencode(q), 4 << 20, AGENT)
            )

        try:
            got = None
            if secs:  # 'get' needs the length (it answers 400 to 0): without one, only the search can help
                try:
                    got = ask("get", track_name=title, artist_name=artist, album_name=album, duration=secs)
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
            if got and got.get("instrumental"):
                self.store[key] = "Instrumental"
                return
            if not got or not got.get("syncedLyrics"):  # another release of the song, same length
                near = [
                    g
                    for g in ask("search", track_name=title, artist_name=artist)
                    if not secs or abs((g.get("duration") or 0) - secs) <= 3
                ]
                near.sort(key=lambda g: not g.get("syncedLyrics"))
                got = next(iter(near), None) if not got or (near and near[0].get("syncedLyrics")) else got
            self.store[key] = (got and parse(got)) or "No lyrics for this track"
        except urllib.error.HTTPError as e:
            # the question itself was refused (not just 'too many'): asking again won't help
            if 400 <= e.code < 500 and e.code != 429:
                self.store[key] = "No lyrics for this track"
            else:
                self.failed(key, "lyrics")
        except Exception:
            self.failed(key, "lyrics")

    def failed(self, key, what):
        debug(what)
        self.store[key] = "Could not reach lrclib.net"

        def retry():
            time.sleep(20)
            self.store.pop(key, None)

        threading.Thread(target=retry, daemon=True).start()

    def move(self, d):
        self.off += d  # scrolls lyrics that have no timings

    def draw(self, w, h, C, secs):  # h lines of width w
        got = self.store.get(self.key, "Nothing playing")
        R = C["R"]
        if isinstance(got, str):
            out = [" " * w] * h
            out[(h - 1) // 2] = C["dim"] + cell(got.center(w), w) + R
            return out
        times, lines = got
        now = bisect_right(times, secs + 0.15) - 1 if times else -1
        rows = []
        at = 0  # long lines wrap
        for i, l in enumerate(lines):
            if i == now:
                at = len(rows)
            rows += [(i, part) for part in wrap(l or ("♪" if times else ""), w)]
        if times:
            top = at - h // 2
        else:
            self.off = top = max(0, min(self.off, len(rows) - h))
        out = []
        for j in range(top, top + h):
            i, l = rows[j] if 0 <= j < len(rows) else (None, "")
            col = (
                C["mauve"] + C["B"]
                if i == now and times
                else C["text"]
                if not times or (i or 0) > now
                else C["dim"]
            )
            out.append(col + cell(l, w) + R)
        return out
