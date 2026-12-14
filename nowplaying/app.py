# Now-playing pane for any MPRIS player (Spotify, Firefox, ...). Catppuccin Mocha.
# keys: space play/pause · p / n previous/next · , / . seek 5s · - / = volume · z shuffle · r repeat
#       the band under the track info shows the v spectrum (again, or \ and |: next/previous design) or the y lyrics
#       library: hjkl or arrows move, h to your playlists, l to the songs, h / l or enter on a folder close / open it · enter play · shift+enter queue (again: take out) · o play the whole list · / find
#                1 playing now · 2 playlists · 3 search · a playlist/album/artist of this song · 0 hide or show it
#       mouse: wheel scrolls, click selects, click again plays, click on the time or volume bar sets it
#              (shift-drag to select text) · q quit
# Files: player.py the D-Bus side · cava.py + designs.py the spectrum · extras.py cover and lyrics
#        library.py the library pane · spotify_db.py reads the Spotify app's own files · search.py searches them · online.py searches online
#        upnext.py the queue · common.py shared helpers · tests/ the tests (python3 -m unittest)
# The library needs 100+ columns or 30+ rows.
import os
import re
import select
import shutil
import signal
import sys
import termios
import time
import tty

from . import __version__, cava
from .common import clean, fit, mmss, save_text, width
from .designs import (
    DESIGNS,
    DIM,
    EMPTY,
    GREEN,
    KEYW,
    LAV,
    LINE,
    MAUVE,
    PEACH,
    PILLS,
    TEXT,
    B,
    R,
    blocks,
    fg,
    key,
    saved_design,
    saved_view,
)
from .extras import Cover, Lyrics, cell_size
from .library import Pane
from .player import Clock, Player, pick, playing_id

COLOURS = dict(
    R=R,
    B=B,
    mauve=fg(MAUVE),
    lav=fg(LAV),
    text=fg(TEXT),
    dim=fg(DIM),
    green=fg(GREEN),
    off=fg(EMPTY),
    line=fg(LINE),
    sel="\x1b[48;2;49;50;68m",
    sel2="\x1b[48;2;24;24;37m",
)


# ---- layout ----
class Layout:
    """Sizes for the current window. box = (column, row, width, height) of the library, or None."""

    def __init__(self, band, listing):
        cols, full = shutil.get_terminal_size()
        self.cols, self.full = cols, full = cols or 80, full or 24  # some consoles report 0 x 0
        self.rows, self.w, self.box = full, max(20, cols - 4), None
        if listing and cols >= 100 and full >= 12:  # wide: library on the right
            lw = min(110, (cols - 7) * 55 // 100)
            self.w = cols - 7 - lw
            self.box = self.w + 6, 1, lw, full
        elif listing and full >= 30 and cols >= 44:  # tall: library underneath
            self.rows = max(20, full * 2 // 5)
            self.box = 3, self.rows + 2, self.w, full - self.rows - 1
        self.side = bool(self.box and self.box[1] == 1)
        self.head = (
            11 if self.rows >= 40 else 9 if self.rows >= 26 else 6 if self.rows >= 20 else 4
        )  # short panes drop the status and album rows
        cw, ch = cell_size()
        self.art = -(-(self.head - 1) * ch // cw)  # columns for a square cover, right of the track info
        if self.head < 6 or self.w - self.art - 2 < 42:
            self.art = 0
        self.text = self.w - (self.art + 2 if self.art else 0)
        self.half = (
            max(0, (self.rows - self.head - 4) // 2) if band else 0
        )  # band rows above / below its centre line
        self.chars = min(256, self.w)


def info(svc, p, secs, lay, design, queued=0):  # -> (lines, key hints, {line number: (bar name, its length)})
    w = lay.text
    div = fg(LINE) + "─" * lay.w + R
    vw = max(8, w - KEYW)
    if not svc:
        return (
            [
                div,
                key("Music") + fg(DIM) + "Nothing playing" + R,
                key("") + fg(DIM) + "start Spotify and press play" + R,
            ],
            "",
            {},
        )
    m = p["Metadata"]
    status = p.get("PlaybackStatus", "Stopped")
    playing = status == "Playing"
    title = clean(m.get("xesam:title")) or "Unknown"
    artist = clean(", ".join(m.get("xesam:artist") or [])) or "Unknown artist"
    length = (m.get("mpris:length") or 0) / 1e6
    loop = p.get("LoopStatus", "None")
    vol = p.get("Volume")
    times = mmss(secs) + " / " + (mmss(length) if length else "--:--")
    pills = max(8, min(PILLS, w - KEYW - len(times) - 2))  # shrink in narrow panes
    icon = fg(GREEN) + "󰐊" if playing else fg(PEACH) + "󰏤"
    on = lambda yes, s: fg(LAV if yes else DIM) + s + R
    track = key("Track") + fg(MAUVE) + B + fit(title, vw) + R
    by = key("Artist") + fg(LAV) + fit(artist, vw) + R
    at = (
        key("Time")
        + blocks(round(pills * secs / length) if length else 0, pills, MAUVE)
        + "  "
        + fg(LAV)
        + times
        + R
    )
    if lay.head == 4:
        lines = [div, track, by, at]
    else:
        lines = [
            div,
            key("Status")
            + icon
            + " "
            + status.lower()
            + R
            + fg(DIM)
            + " · "
            + svc.split(".")[3]
            + (" · shuffle" if p.get("Shuffle") else "")
            + {"Track": " · repeat song", "Playlist": " · repeat all"}.get(loop, "")
            + (" · %d queued" % queued if queued else "")
            + R,
            track,
            by,
            key("Album") + fg(DIM) + fit(clean(m.get("xesam:album")), vw) + R,
            at,
        ]
    bars = {lines.index(at): ("time", pills)}
    if lay.head >= 9:
        lines.append(
            key("Volume")
            + (
                blocks(round(pills * min(1, vol)), pills, LAV) + "  " + fg(LAV) + "%d%%" % round(vol * 100)
                if vol is not None
                else fg(DIM) + "--"
            )
            + R
        )
        if vol is not None:
            bars[6] = "volume", pills
        lines.append(
            key("Mode")
            + on(p.get("Shuffle"), "z shuffle")
            + "   "
            + on(loop != "None", "r repeat" + {"Track": " song", "Playlist": " all"}.get(loop, ""))
        )
    keys = "󰒮 p   " + ("󰏤" if playing else "󰐊") + " space   󰒭 n" + ("   \\ " + design if design else "")
    for hint in (() if design else ("v spectrum",)) + ("y lyrics", ", . seek", "- = vol"):  # as many as fit
        if len(keys) + 3 + len(hint) > lay.w:
            break
        keys += "   " + hint
    return lines, fg(DIM) + fit(keys, lay.w) + R, bars


# ---- screen ----
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Screen:
    """Writes only the lines that changed."""

    def __init__(self):
        self.last = {}

    def wipe(self):
        self.last.clear()
        sys.stdout.write("\x1b[2J")  # goes out together with the next draw

    def draw(self, lines, lay, library):
        buf = []
        for i in range(lay.full if lay.side else lay.rows):
            l = "  " + lines[i] if i < len(lines) and lines[i] else ""
            if self.last.get(i) == l:
                continue
            self.last[i] = l  # beside the library, pad with spaces: erasing would go to the window's edge
            end = " " * max(0, lay.box[0] - 2 - width(ANSI.sub("", l))) if lay.side else "\x1b[K"
            buf.append("\x1b[%d;1H%s%s" % (i + 1, l, end))
        for i, l in enumerate(library or []):
            if self.last.get(("list", i)) == l:
                continue
            self.last["list", i] = l
            buf.append("\x1b[%d;%dH\x1b[K%s" % (lay.box[1] + i, lay.box[0], l))
        if buf:
            sys.stdout.write("".join(buf))
        sys.stdout.flush()


# ---- keyboard and mouse ----
KEYS = {
    "\x1b[C": "right",
    "\x1b[D": "left",
    "\x1bOC": "right",
    "\x1bOD": "left",
    "\x1b[A": "up",
    "\x1b[B": "down",
    "\x1bOA": "up",
    "\x1bOB": "down",
    "\x1b[5~": "pgup",
    "\x1b[6~": "pgdn",
    "\x1b[H": "home",
    "\x1b[F": "end",
    "\x1bOH": "home",
    "\x1bOF": "end",
    "\x1b[1~": "home",
    "\x1b[4~": "end",
    "\x1bOM": "queue",
    "\x1b[13;2u": "queue",
    "\x1b[27;2;13~": "queue",  # shift+enter: Konsole, and others
    "\x1b": "esc",
    "\r": "enter",
    "\n": "enter",
    "\t": "tab",
    "\x7f": "backspace",
    "\b": "backspace",
}
TOKEN = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1bO.|[\s\S]")


def read_keys(fd):  # names, characters, or ('mouse', button, col, row)
    for m in TOKEN.finditer(os.read(fd, 4096).decode(errors="ignore")):
        if m[1]:
            if m[4] == "M":
                yield "mouse", int(m[1]), int(m[2]), int(m[3])
        elif m[0] in KEYS:
            yield KEYS[m[0]]
        elif len(m[0]) == 1:
            yield m[0]


# ---- the program ----
class App:
    TICK = 0.1  # seconds between looks when no spectrum frame arrives

    def __init__(self):
        self.player = Player()
        self.clock = Clock()
        self.screen = Screen()
        self.spectrum = cava.available()
        self.cover = Cover()
        self.lyrics = Lyrics()
        self.pane = Pane(self.player.play)
        lib = self.pane.lib
        self.player.same, self.player.playable, self.player.refused = (
            lib.same,
            lib.playable,
            self.pane.refused,
        )
        self.design, self.view, self.show = saved_design(), saved_view(), True
        self.dirty = True  # the layout must be worked out again
        self.quit = False
        self.cava = None
        self.bars = {}

    def listing(self):
        return self.show and "spotify" in (self.player.cur[0] or "")

    def set_view(self, name):
        self.view = name
        save_text("view", name)
        self.dirty = True

    def arrange(self):  # after a resize, or a change of what's shown
        self.dirty = False
        self.listed = self.listing()
        self.band = self.view if self.view != "wave" else "wave" if self.spectrum else None
        self.lay = lay = Layout(self.band, self.listed)
        if self.cava:
            self.cava.stop()
            self.cava = None
        d = DESIGNS[self.design]
        n = d["n"](lay.chars, 2 * lay.half)
        self.memo = {}
        self.top = self.bot = [1] * n
        self.still = 0
        if lay.half and self.band == "wave":
            self.cava = cava.Cava(n, d["maxv"](lay.half), d["stereo"])
        self.cover.wiped()
        self.screen.wipe()

    def frame(self):  # take a spectrum frame; False = nothing worth drawing
        got = self.cava.read()
        if not got:
            return False
        self.still = self.still + 1 if got == (self.top, self.bot) else 0
        self.top, self.bot = got
        feed = DESIGNS[self.design].get("feed")
        if feed:
            feed(self.memo, *got)
        return self.still < 30  # silence: let trails fade out, then rest

    def on_mouse(self, button, x, y):
        box = self.lay.box
        if box and x >= box[0] and y >= box[1]:
            if button in (64, 65):
                self.pane.wheel(x - box[0], -3 if button == 64 else 3)
            elif button == 0:
                self.pane.click(x - box[0], y - box[1])
        elif self.band == "lyrics" and button in (64, 65):
            self.lyrics.move(-3 if button == 64 else 3)
        elif button == 0 and y - 1 in self.bars:
            name, n = self.bars[y - 1]
            at = x - 3 - KEYW
            if 0 <= at < n:
                self.player.seek(at / n) if name == "time" else self.player.volume((at + 1) / n)

    def on_key(self, k):
        pane, player, boxed = self.pane, self.player, self.lay.box
        if not (boxed and pane.typing) and (k == "0" or (k in ("1", "2", "3") and not self.show)):
            self.show = k != "0" or not self.show
            self.dirty = True
            if k != "0":
                pane.key(k)
        elif boxed and pane.key(k):
            pass
        elif k in ("q", "Q"):
            self.quit = True
        elif k in ("\\", "|", "v") and self.spectrum:
            if self.view == "wave":
                self.design = (self.design + (-1 if k == "|" else 1)) % len(DESIGNS)
                save_text("design", DESIGNS[self.design]["name"])
            self.set_view("wave")
        elif k == "y":
            self.set_view("wave" if self.view == "lyrics" else "lyrics")  # again: back to the spectrum
        elif k in (",", ".", "<", ">", "+", "=", "-", "z", "r"):
            player.adjust(k)
        elif k == "n" and pane.queue.skip():
            pass
        elif k in (" ", "n", "p"):
            player.control({" ": "PlayPause", "n": "Next", "p": "Previous"}[k])

    def draw_band(self, p, m, secs):
        lay, n = self.lay, 2 * self.lay.half
        if self.band == "wave":
            return DESIGNS[self.design]["draw"](self.top, self.bot, lay.half, lay.chars, self.memo)
        self.lyrics.track(
            m.get("xesam:title") or "",
            ", ".join((m.get("xesam:artist") or [])[:1]),
            m.get("xesam:album") or "",
            (m.get("mpris:length") or 0) / 1e6,
        )
        return self.lyrics.draw(lay.chars, n, COLOURS, secs)

    def draw(self):
        lay = self.lay
        svc, p = self.player.snapshot()
        m = p["Metadata"] if svc else {}
        secs = 0
        if svc:
            secs = self.clock.read(p, m.get("mpris:trackid") or m.get("xesam:title"))
            length = (m.get("mpris:length") or 0) / 1e6
            if length:
                secs = min(secs, length)
            if "spotify" in svc:
                self.pane.queue.tick(
                    playing_id(p),
                    length - secs if length else 1e9,
                    bool(p.get("Shuffle")),
                    p.get("LoopStatus"),
                    p.get("PlaybackStatus") == "Playing",
                )
        head, keys, self.bars = info(
            svc,
            p,
            secs,
            lay,
            DESIGNS[self.design]["name"] if self.band == "wave" else None,
            len(self.pane.queue.items),
        )
        lines = (head + [""] * lay.head)[: lay.head]
        if lay.art and not self.cover.sharp:  # terminals without pictures: coloured blocks beside the text
            art = self.cover.blocks(m.get("mpris:artUrl"), lay.art, lay.head - 1)
            lines = lines[:1] + [
                l + " " * (lay.text + 2 - width(ANSI.sub("", l))) + a for l, a in zip(lines[1:], art)
            ]
        if lay.half:
            rule = fg(LINE) + "─" * lay.chars + R
            lines += [rule, *self.draw_band(p, m, secs), rule]
        else:
            lines.append(fg(LINE) + "─" * lay.w + R)
        library = None
        if lay.box and svc:
            self.pane.track(playing_id(p), clean(m.get("xesam:title")))
            library = self.pane.draw(
                lay.box[2], lay.box[3], COLOURS, p.get("PlaybackStatus") == "Playing", lay.box[0]
            )
        self.screen.draw(lines + ["", keys], lay, library)
        if lay.art and self.cover.sharp:
            self.cover.sync(m.get("mpris:artUrl"), 3 + lay.text + 2, 2, lay.art, lay.head - 1)

    def loop(self, fd):
        drawn = 0.0
        while not self.quit:
            fresh = self.dirty or self.listing() != self.listed
            if fresh:
                self.arrange()
            if self.cava:
                self.cava.check()
            proc = self.cava and self.cava.proc
            ready = select.select([fd] + ([proc.stdout] if proc else []), [], [], 0 if fresh else self.TICK)[
                0
            ]
            if fd in ready:
                for k in read_keys(fd):
                    self.on_mouse(*k[1:]) if k[0] == "mouse" else self.on_key(k)
                if self.dirty:
                    continue
                fresh = True
            if proc and proc.stdout in ready and self.frame():
                fresh = True
            now = time.monotonic()
            if fresh or now - drawn >= self.TICK:
                self.draw()
                drawn = now

    def run(self):
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)

        def resized(*_):
            self.dirty = True

        def leave(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGWINCH, resized)
        for s in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, leave)
        self.player.start()
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1006h")
        try:
            tty.setcbreak(fd)
            self.loop(fd)
        except KeyboardInterrupt:
            pass
        finally:
            if self.cava:
                self.cava.stop()
            try:  # fails harmlessly if the window is already gone
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
                self.cover.clear()
                sys.stdout.write(R + "\x1b[?7h\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l")
                sys.stdout.flush()
            except (OSError, termios.error):
                pass


def once(what):  # one line for fastfetch: 'track' or 'bar'. Empty if nothing is playing.
    svc, p = pick()
    if not svc or p.get("PlaybackStatus") == "Stopped":
        return ""
    m = p["Metadata"]
    if what == "track":
        icon = fg(GREEN) + "󰐊" if p.get("PlaybackStatus") == "Playing" else fg(PEACH) + "󰏤"
        artist = clean(", ".join(m.get("xesam:artist") or []))
        return (
            icon
            + " "
            + fg(MAUVE)
            + B
            + fit(clean(m.get("xesam:title")) or "Unknown", 34)
            + R
            + (fg(DIM) + " · " + fg(LAV) + fit(artist, 26) + R if artist else "")
        )
    length = (m.get("mpris:length") or 0) / 1e6
    secs = (p.get("Position") or 0) / 1e6
    if length:
        secs = min(secs, length)
    return (
        blocks(round(PILLS * secs / length) if length else 0, PILLS, MAUVE)
        + "  "
        + fg(LAV)
        + (mmss(secs) + " / " + mmss(length) if length else "")
        + R
    )


USAGE = """usage: nowplaying [option]

  (no option)         open the player
  --line track|bar    print one line about the current song, for status bars and fetch tools
  --check             show what is installed and what was found
  --version, --help
"""


def check():
    from . import spotify_db

    try:
        import PIL

        pillow = PIL.__version__
    except ImportError:
        pillow = None
    path = spotify_db.database()
    # not the path itself: it has the account's number in it, and this output ends up in bug reports
    db = path and next(
        (n for part, n in (("/.var/", "Flatpak"), ("/snap/", "Snap")) if part in path), "found"
    )
    svc = pick()[0]
    rows = (
        ("cava", shutil.which("cava"), "no spectrum without it"),
        ("Pillow", pillow, "no covers without it"),
        ("cover pictures", "sharp" if Cover().sharp else "coloured blocks", ""),
        ("Spotify library", db, "install the Spotify app, log in and play something once"),
        ("player", svc, "nothing is running right now"),
    )
    for name, found, hint in rows:
        print("%s %-16s %s" % ("ok" if found else "--", name, found or "not found: " + hint))


def main(args=None):
    args = sys.argv[1:] if args is None else args
    if not args:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            sys.exit("nowplaying: needs a terminal")
        App().run()
    elif args[0] == "--line" and args[1:] in (["track"], ["bar"]):
        out = once(args[1])
        if out:
            print(out)
    elif args == ["--check"]:
        check()
    elif args == ["--version"]:
        print("nowplaying", __version__)
    elif args[0] in ("-h", "--help"):
        print(USAGE, end="")
    else:
        sys.exit(USAGE)
