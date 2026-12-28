"""What every part shares: files in ~/.cache, web requests, text widths, and comparing names."""

import contextlib
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request

from . import __version__

MAC = sys.platform == "darwin"
CACHE_DIR = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
# lrclib.net and MusicBrainz ask their callers for a name and a way to get in touch
AGENT = f"SpotifyNowPlayingTUI/{__version__} ( https://github.com/cat-mcs/SpotifyNowPlayingTUI )"


def cache_path(name):
    return os.path.join(CACHE_DIR, "nowplaying-" + name)


def load_text(name):
    try:
        with open(cache_path(name)) as f:
            return f.read().strip()
    except OSError:
        return ""


def save_text(name, text):
    """Swap the whole file in at once: other threads, or another nowplaying, may be saving it too."""
    with contextlib.suppress(OSError):
        os.makedirs(CACHE_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f"nowplaying-{name}.", suffix=".tmp", dir=CACHE_DIR)
        try:
            with open(fd, "w") as f:
                f.write(text)
            os.replace(tmp, cache_path(name))
        except OSError:
            os.unlink(tmp)


def debug(what):
    """With NOWPLAYING_DEBUG=1, log what just went wrong to ~/.cache/nowplaying-debug.log."""
    if os.environ.get("NOWPLAYING_DEBUG"):
        with contextlib.suppress(OSError):
            fd = os.open(cache_path("debug.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with open(fd, "a") as f:
                f.write(f"{time.strftime('%F %T')} {what}\n{traceback.format_exc()}\n")


def background(job, *args):
    """Run job in a thread. What goes wrong there goes to the debug log, not over the screen."""

    def run():
        try:
            job(*args)
        except Exception:
            debug(job.__qualname__)

    threading.Thread(target=run, daemon=True).start()


def fetch(url, agent="Mozilla/5.0", **query):
    if query:
        url += "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(url, headers={"User-Agent": agent})
    with urllib.request.urlopen(request, timeout=10) as r:
        return r.read(20 << 20)


# ---- text, measured in terminal cells ----
# stacked accents, joiners and variation selectors: terminals disagree about their width
MARKS = re.compile("[\u0300-\u036f\u20d0-\u20ff\u200b-\u200f\ufe00-\ufe0f]")


def clean(s):
    """Text from elsewhere, safe to print: no hidden escape codes, nothing that upsets the columns."""
    s = str(s or "")
    if s.isascii() and s.isprintable():
        return s
    s = MARKS.sub("", unicodedata.normalize("NFC", s))
    return "".join(c if c.isprintable() else " " for c in s)


def char_width(c):
    if unicodedata.category(c) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def width(s):
    return len(s) if s.isascii() else sum(map(char_width, s))


def fit(s, w):
    """Cut to at most w cells."""
    if width(s) <= w:
        return s
    out, room = "", w - 1  # one for the …
    for c in s:
        room -= char_width(c)
        if room < 0:
            break
        out += c
    return out + "…" if w > 0 else ""


def cell(s, w):
    """Cut or pad to exactly w cells."""
    s = fit(s, w)
    return s + " " * (w - width(s))


def wrap(s, w):
    """Lines of at most w cells, broken at spaces, or anywhere in text written without them."""
    lines, line = [], ""
    for word in s.split(" "):
        if line and width(line) + 1 + width(word) <= w:
            line += " " + word
            continue
        if line:
            lines.append(line)
        while width(word) > w > 1:
            n = next(n for n in range(len(word), 0, -1) if width(word[:n]) <= w)
            lines.append(word[:n])
            word = word[n:]
        line = word
    return [*lines, line]


def mmss(secs):
    return "%d:%02d" % divmod(max(0, int(secs)), 60)


# ---- comparing names ----
PLAIN = str.maketrans("$øłđðı", "solddi", "'’‘`")
PLAIN.update(str.maketrans({"æ": "ae", "œ": "oe", "þ": "th", "&": " and "}))
INITIALS = re.compile(r"(?<=\b\w)\.(?=\w\b)")
NOT_WORDS = re.compile(r"[\W_]+")


def fold(s):
    """As typed on a plain keyboard: 'Sigur Rós' -> 'sigur ros', 'A$AP' -> 'asap', 'R.E.M.' -> 'rem'."""
    s = str(s).casefold().translate(PLAIN)
    if not s.isascii():
        s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return NOT_WORDS.sub(" ", INITIALS.sub("", s)).strip()


def norm(s):
    return fold(s).replace(" ", "")


def bare(title):
    """Without '(feat. …)'."""
    return re.sub(r"\s*[(\[](feat|ft|with)\b.*?[)\]]", "", title, flags=re.I).strip()
