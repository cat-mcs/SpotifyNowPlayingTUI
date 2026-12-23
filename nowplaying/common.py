"""Shared by every part of nowplaying: text widths, clean-up of foreign text, web requests, files in ~/.cache."""

import os
import re
import sys
import tempfile
import time
import traceback
import unicodedata
import urllib.request

from . import __version__

MAC = sys.platform == "darwin"  # the one place that asks: everything else goes by this
CACHE_DIR = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
# for the services that ask to be told who is calling (lrclib.net, MusicBrainz)
AGENT = "SpotifyNowPlayingTUI/%s ( https://github.com/cat-mcs/SpotifyNowPlayingTUI )" % __version__


def cache_path(name):
    return os.path.join(CACHE_DIR, "nowplaying-" + name)


def spotify_dirs():  # where the Spotify app keeps its files: Flatpak, normal package, Snap, macOS
    home = os.path.expanduser("~")
    return [
        home + "/.var/app/com.spotify.Client/cache/spotify",
        os.path.join(CACHE_DIR, "spotify"),
        home + "/snap/spotify/common/.cache/spotify",
        home + "/snap/spotify/current/.cache/spotify",
        home + "/Library/Application Support/Spotify/PersistentCache",
    ]


def load_text(name):
    try:
        with open(cache_path(name)) as f:
            return f.read().strip()
    except OSError:
        return ""


def save_text(name, text):  # whole file or nothing; readable by the user only
    # each save writes its own temporary file (mkstemp makes it 0600), so saves from several threads or
    # several copies of nowplaying never write into one another's
    tmp = None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="nowplaying-%s." % name, suffix=".tmp", dir=CACHE_DIR)
        with open(fd, "w") as f:
            f.write(text)
        os.replace(tmp, cache_path(name))
        return True
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def debug(what):  # with NOWPLAYING_DEBUG=1: what went wrong, and where, in ~/.cache/nowplaying-debug.log
    if not os.environ.get("NOWPLAYING_DEBUG"):
        return
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        fd = os.open(cache_path("debug.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with open(fd, "a") as f:
            f.write("%s %s\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), what, traceback.format_exc()))
    except OSError:
        pass


def fetch(url, limit=20 << 20, agent="Mozilla/5.0"):
    req = urllib.request.Request(url, headers={"User-Agent": agent})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(limit)


# ---- text ----
MARKS = re.compile("[̀-ͯ⃐-⃿​-‏︀-️]")  # stacked accents and joiners upset column widths


def clean(s):  # also drops escape codes hidden in a title
    s = str(s or "")
    if s.isascii() and s.isprintable():  # most titles: nothing to do
        return s
    return MARKS.sub(
        "",
        unicodedata.normalize("NFC", "".join(c if c.isprintable() or c == "‍" else " " for c in str(s or ""))),
    )


def cw(c):
    return 0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1


def width(s):
    return len(s) if s.isascii() else sum(map(cw, s))


def fit(s, w):  # cut to at most w terminal cells
    if width(s) <= w:
        return s
    out, n = [], 0
    for c in s:
        if n + cw(c) > w - 1:
            break
        out.append(c)
        n += cw(c)
    return "".join(out) + "…" if w > 0 else ""


def clip(s, w):  # cut text that has colour codes in it to at most w cells; the codes all stay
    out, n = [], 0
    for m in CODE.finditer(s):
        if m[1]:
            out.append(m[1])
            continue
        n += cw(m[2])
        if n > w:
            continue
        out.append(m[2])
    return "".join(out)


CODE = re.compile(
    r"(\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b_[^\x1b]*\x1b\\)|([\s\S])"
)


def cell(s, w):  # cut or pad to exactly w terminal cells
    s = fit(s, w)
    return s + " " * (w - width(s))


def wrap(s, w):  # break at spaces, or anywhere in text written without them
    rows, part = [], ""
    for word in s.split(" "):
        if part and width(part) + 1 + width(word) <= w:
            part += " " + word
            continue
        if part:
            rows.append(part)
        while width(word) > w > 1:
            n = i = 0
            while n + cw(word[i]) <= w:
                n += cw(word[i])
                i += 1
            rows.append(word[:i])
            word = word[i:]
        part = word
    return rows + [part]


def mmss(secs):
    s = max(0, int(secs))
    return "%d:%02d" % (s // 60, s % 60)


# ---- comparing names ----
OTHER = re.compile(r"[\W_]+")  # all but letters and digits, the same ones str.isalnum() takes
INITIALS = re.compile(r"(?<=\b\w)\.(?=\w\b)")


def norm(s):
    return OTHER.sub("", str(s).casefold())


def bare(s):
    return re.sub(r"\s*[\(\[](feat|ft|with)\b.*?[\)\]]", "", str(s), flags=re.I).strip()  # without (feat. …)


PLAIN = str.maketrans(
    {
        "$": "s",
        "ø": "o",
        "ł": "l",
        "æ": "ae",
        "œ": "oe",
        "ß": "ss",
        "đ": "d",
        "ð": "d",
        "þ": "th",
        "ı": "i",
        "&": " and ",
        "'": "",
        "’": "",
        "‘": "",
        "`": "",
    }
)


def fold(s):  # as typed on a plain keyboard: 'Sigur Rós' -> 'sigur ros', 'JAŸ-Z' -> 'jay z'
    s = str(s).casefold().translate(PLAIN)
    if not s.isascii():
        s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = INITIALS.sub("", s)  # R.E.M. -> rem
    return " ".join(OTHER.sub(" ", s).split())
