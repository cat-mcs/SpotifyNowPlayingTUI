"""The program itself: layout, drawing, keys and the main loop.

Left: the current song, its cover, and a band with the spectrum or the lyrics. Right (or underneath in a tall
window): the library. All keys are listed in the README.
"""

import os
import re
import select
import shutil
import signal
import sys
import termios
import time
import tty
from collections import deque

from . import __version__, cava
from .common import MAC, clean, fit, load_text, mmss, save_text, width, wrap
from .designs import DESIGNS, TRAIL
from .extras import Cover, Lyrics, cell_size, reader
from .library import Library
from .pane import ICON, Pane
from .player import Clock, Player, backend, is_spotify, pick, playing_id
from .spotify_db import database
from .theme import B, R, blend, detect, recall, theme, tint, tint_background

LABEL, PILLS = 10, 32  # cells of the column of labels, and pills in a bar where there is room
LOOPS = {"Track": "repeat song", "Playlist": "repeat all"}


# ---- layout ----
class Layout:
    """Sizes for the current window. box = (column, row, width, height) of the library, or None."""

    def __init__(self, band, listing):
        cols, full = shutil.get_terminal_size()
        cols, full = cols or 80, full or 24  # some consoles report 0 x 0
        self.full, self.rows, self.w, self.box = full, full, max(20, cols - 4), None
        # No band (lyrics hidden, and no spectrum): the track info needs only its own rows, so it goes across
        # the top and the library takes the rest of the window. Too short for that: beside it, as usual.
        stacked = listing and not band and full >= 28 and cols >= 44
        if stacked:
            self.head = 11 if full >= 50 else 9 if full >= 36 else 6
            self.rows = self.head + 3  # the info, a rule, a blank line and the keys
            self.box = 3, self.rows + 2, self.w, full - self.rows - 1
        elif listing and cols >= 100 and full >= 12:  # wide: library on the right
            lw = min(110, (cols - 7) * 55 // 100)
            self.w = cols - 7 - lw
            self.box = self.w + 6, 1, lw, full
        elif listing and full >= 30 and cols >= 44:  # tall: library underneath
            self.rows = max(20, full * 2 // 5)
            self.box = 3, self.rows + 2, self.w, full - self.rows - 1
        self.side = bool(self.box and self.box[1] == 1)
        if not stacked:  # short panes drop the status and album rows
            self.head = 11 if self.rows >= 40 else 9 if self.rows >= 26 else 6 if self.rows >= 20 else 4
        cw, ch = cell_size()
        self.art = -(-(self.head - 1) * ch // cw)  # columns for a square cover, at the right edge
        if self.head < 6 or self.w - self.art - 2 < 42:
            self.art = 0
        self.text = self.w - (self.art + 2 if self.art else 0)
        self.half = max(0, (self.rows - self.head - 4) // 2) if band else 0  # half the rows of the band


def label(name):
    return f"{theme.accent}{name:<{LABEL}}{R}"


def pills(n, total, colour):
    return f"{colour}{'■' * n}{theme.off}{'□' * (total - n)}{R}"


def info(name, p, secs, lay, queued):
    """The lines about the song, and the bars in them as {number of the line: (what it shows, its length)}."""
    w, rule = lay.text, theme.dim + "─" * lay.w + R
    text = lambda what, colour, value: label(what) + colour + fit(value, max(8, w - LABEL)) + R
    if not name:
        hint = backend.problem() or f"start {'Spotify or Music' if MAC else 'Spotify'} and press play"
        hint = [text("", theme.dim, line) for line in wrap(hint, max(8, w - LABEL))[:3]]
        return [rule, text("Music", theme.dim, "Nothing playing"), *hint], {}
    m, status, vol = p["Metadata"], p.get("PlaybackStatus", "Stopped"), p.get("Volume")
    length, repeat = (m.get("mpris:length") or 0) / 1e6, LOOPS.get(p.get("LoopStatus"))
    title = text("Track", theme.accent + B, clean(m.get("xesam:title")) or "Unknown")
    artist = text("Artist", theme.second, clean(", ".join(m.get("xesam:artist") or [])) or "Unknown artist")
    times = f"{mmss(secs)} / {mmss(length) if length else '--:--'}"
    n = max(8, min(PILLS, w - LABEL - len(times) - 2))  # shrink in narrow panes
    done = pills(round(n * secs / length) if length else 0, n, theme.accent)
    at = f"{label('Time')}{done}  {theme.second}{times}{R}"
    if lay.head == 4:
        return [rule, title, artist, at], {3: ("time", n)}
    notes = name.split(".")[0], p.get("Shuffle") and "shuffle", repeat, queued and f"{queued} queued"
    notes, room = [" · " + note for note in notes if note], max(1, w - LABEL - 2 - len(status))
    while len(notes) > 1 and len("".join(notes)) > room:
        notes.pop()  # the last ones matter least
    playing = status == "Playing"
    state = f"{theme.good if playing else theme.warn}{ICON[playing]} {status.lower()}{R}"
    state = f"{label('Status')}{state}{theme.dim}{fit(''.join(notes), room)}{R}"
    lines = [rule, state, title, artist, text("Album", theme.dim, clean(m.get("xesam:album"))), at]
    bars = {5: ("time", n)}
    if lay.head >= 9:
        volume = theme.dim + "--"
        if vol is not None:
            volume = f"{pills(round(n * min(1, vol)), n, theme.second)}  {theme.second}{round(vol * 100)}%"
            bars[6] = "volume", n
        on = lambda yes, what: (theme.second if yes else theme.dim) + what + R
        mode = on(p.get("Shuffle"), "z shuffle") + "   " + on(repeat, "r " + (repeat or "repeat"))
        lines += [label("Volume") + volume + R, label("Mode") + mode]
    return lines, bars


def hints(playing, w, design, spectrum):  # the keys, as many as fit
    out = f"󰒮 p   {ICON[not playing]} space   󰒭 n" + (f"   \\ {design}" if design else "")
    for hint in ["v spectrum"] * (spectrum and not design) + ["y lyrics", ", . seek", "- = vol", "c colours"]:
        if len(out) + 3 + len(hint) > w:
            break
        out += "   " + hint
    return theme.dim + fit(out, w) + R


# ---- screen ----
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def bare_width(s):
    return width(ANSI.sub("", s))


class Screen:
    """Writes only the lines that changed."""

    def __init__(self):
        self.last = {}

    def wipe(self):
        self.last.clear()
        sys.stdout.write("\x1b[2J")  # goes out together with the next draw

    def changed(self, row, col, text):
        old, self.last[row, col] = self.last.get((row, col)), text
        return text != old

    def draw(self, lines, lay, library):
        out = []
        for n in range(lay.full if lay.side else lay.rows):
            text = "  " + lines[n] if n < len(lines) and lines[n] else ""
            if self.changed(n + 1, 1, text):  # beside the library, pad with spaces: erasing would wipe it too
                end = " " * (lay.box[0] - 2 - bare_width(text)) if lay.side else "\x1b[K"
                out.append(f"\x1b[{n + 1};1H{text}{end}")
        for n, text in enumerate(library or []):
            col, row = lay.box[0], lay.box[1] + n
            if self.changed(row, col, text):
                out.append(f"\x1b[{row};{col}H\x1b[K{text}")
        sys.stdout.write("".join(out))
        sys.stdout.flush()


# ---- keyboard and mouse ----
KEYS = {"\r": "enter", "\n": "enter", "\t": "tab", "\x7f": "backspace", "\b": "backspace", "\x1b": "esc"}
KEYS.update({"\x1b[27u": "esc", "\x1b[5~": "pgup", "\x1b[6~": "pgdn", "\x1b[1~": "home", "\x1b[4~": "end"})
KEYS.update({"\x1bOM": "queue", "\x1b[13;2u": "queue", "\x1b[27;2;13~": "queue"})  # shift+enter
for code, name in dict(A="up", B="down", C="right", D="left", H="home", F="end").items():
    KEYS["\x1b[" + code] = KEYS["\x1bO" + code] = name
TOKEN = re.compile(
    r"\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1bO.|[\s\S]"
)
# The keyboard protocol of kitty, Ghostty, WezTerm, foot and others, asked for on starting: without it they
# send shift+enter as a plain enter. It also sends esc, ctrl+c and ctrl+z as escape codes: those then raise no
# signal, so read_keys() stops the program itself, and suspends it.
PROTOCOL_ON, PROTOCOL_OFF = "\x1b[>1u", "\x1b[<u"
CSI_U = re.compile(r"\x1b\[(\d+);(\d+)u")
CTRL_C, CTRL_Z = "\x1b[99;5u", "\x1b[122;5u"


def unlocked(s):  # caps lock and num lock taken out of a protocol key
    m = CSI_U.fullmatch(s)
    if not m:
        return s
    mods = (int(m[2]) - 1) & ~(64 | 128)
    return f"\x1b[{m[1]};{mods + 1}u" if mods else f"\x1b[{m[1]}u"


def read_keys(fd):  # names, characters, or ('mouse', button, col, row)
    for m in TOKEN.finditer(os.read(fd, 4096).decode(errors="ignore")):
        s = unlocked(m[0])
        if m[1]:
            if m[4] == "M":
                yield "mouse", int(m[1]), int(m[2]), int(m[3])
        elif s == CTRL_C:
            raise KeyboardInterrupt
        elif s == CTRL_Z:
            yield "suspend"
        elif s in KEYS:
            yield KEYS[s]
        elif len(m[0]) == 1:
            yield m[0]


# ---- the program ----
# alternate screen, no cursor, no line wrap, mouse reports, keyboard protocol; and back. The protocol last:
# the alternate screen keeps its own, which goes when it does
SCREEN_ON = "\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1006h" + PROTOCOL_ON
SCREEN_OFF = R + PROTOCOL_OFF + "\x1b[?7h\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l"
# the terminal's own background: set it, and back to the terminal's setting
SET_BG, RESET_BG = "\x1b]11;rgb:%02x/%02x/%02x\x1b\\", "\x1b]111\x1b\\"
KONSOLE_BG = "\x1b]11;#%02x%02x%02x\x1b\\"  # Konsole (seen in 26.08) ignores both of those, but takes this
TINTS = "cover", "background", "off"  # what c goes through: the cover's hue, the background's too, none


class App:
    TICK = 0.1  # seconds between looks when no spectrum frame arrives
    FADE, STEP = 0.5, 0.03  # colours follow a new cover over FADE seconds, a step every STEP
    REST = 30  # after so many frames of silence the spectrum stands still: by then trails have faded out

    def __init__(self):
        self.lib = Library()
        self.player = Player(self.lib)
        self.pane = Pane(self.lib, self.player.play)
        self.player.refused = self.pane.refused
        self.clock, self.screen, self.cover, self.lyrics = Clock(), Screen(), Cover(), Lyrics()
        self.spectrum, self.cava = cava.available(), None
        self.design = load_text("design") if load_text("design") in DESIGNS else next(iter(DESIGNS))
        self.view = "lyrics" if load_text("view") == "lyrics" else "wave"  # of the band under the song
        self.tinting = load_text("tint") if load_text("tint") in TINTS else TINTS[0]
        self.wanted = self.fade = self.shown = None  # see follow_cover()
        self.fading = self.painted = False  # painted: the terminal's background is ours
        self.show = True  # the library
        self.bars = {}  # see info()
        self.dirty = True  # the layout must be worked out again
        self.quit = False

    def listing(self):
        return self.show and is_spotify(self.player.cur[0])

    def arrange(self):  # after a resize, or a change of what's shown
        self.dirty = False
        self.listed = self.listing()
        self.band = "lyrics" if self.view == "lyrics" else "wave" if self.spectrum else None
        self.lay = lay = Layout(self.band, self.listed)
        if not lay.box:
            self.pane.stop_typing()  # or what was typed would reach the player's keys: q, space, n…
        if self.cava:
            self.cava.stop()
            self.cava = None
        stereo = self.design == "stereo"
        bars, top = (2 * lay.w, 4 * lay.half) if stereo else ((lay.w + 1) // 2, 2 * lay.half)
        self.heights = [1] * bars, [1] * bars  # the last frame: the top channel, the bottom one
        self.trail, self.frames, self.still = deque(maxlen=TRAIL), 0, 0
        if lay.half and self.band == "wave":
            self.cava = cava.Cava(bars, top, stereo)
        self.cover.wiped()
        self.screen.wipe()

    def frame(self):  # take a spectrum frame -> False if there is nothing worth drawing
        got = self.cava.read()
        if not got:
            return False
        self.still = self.still + 1 if got == self.heights else 0
        self.heights = got
        self.frames += 1
        if self.frames % 3 == 0:
            self.trail.appendleft(got[0])
        return self.still < self.REST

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
            what, n = self.bars[y - 1]
            at = x - 3 - LABEL
            if 0 <= at < n:
                self.player.seek(at / n) if what == "time" else self.player.volume((at + 1) / n)

    def on_key(self, k):
        pane, boxed = self.pane, self.lay.box
        if k == "suspend":  # ctrl+z, from a terminal with the keyboard protocol
            os.kill(os.getpid(), signal.SIGTSTP)  # to suspend(), as from any other terminal
        elif not (boxed and pane.typing) and (k == "0" or (k in ("1", "2", "3", "4") and not self.show)):
            self.show = k != "0" or not self.show
            self.dirty = True
            if k != "0":
                pane.key(k)
        elif boxed and pane.key(k):
            pass
        elif k in ("q", "Q"):
            self.quit = True
        elif k == "y" or (k in ("\\", "|", "v") and self.spectrum):
            if k in ("\\", "|") and self.view == "wave":
                names = list(DESIGNS)
                self.design = names[(names.index(self.design) + (-1 if k == "|" else 1)) % len(names)]
                save_text("design", self.design)
            self.view = "lyrics" if k == "y" and self.view == "wave" else "wave"  # y again: back
            save_text("view", self.view)
            self.dirty = True
        elif k == "c":  # the background only where the terminal said what it was, so it can be put back
            modes = [t for t in TINTS if t != "background" or theme.from_terminal]
            now = self.tinting if self.tinting in modes else "cover"  # what it shows where it can't
            self.tinting = modes[(modes.index(now) + 1) % len(modes)]
            save_text("tint", self.tinting)
        elif k in (",", ".", "<", ">", "+", "=", "-", "z", "r"):
            self.player.adjust(k)
        elif k in (" ", "n", "p") and not (k == "n" and pane.queue.skip()):
            self.player.do({" ": "PlayPause", "n": "Next", "p": "Previous"}[k])

    def follow_cover(self, url):  # the theme, tinted by the playing song's cover, fading to each new one
        mode = "cover" if self.tinting == "background" and not theme.from_terminal else self.tinting
        wanted = url if mode != "off" else None, mode
        found = self.cover.colours(wanted[0]) if wanted != self.wanted else None
        if found is not None:  # else the colours stay, also while a cover loads
            new = (tint_background if mode == "background" else tint)(theme.base, found)
            self.wanted, self.fade = wanted, (self.shown or theme.base, new, time.monotonic())
        if not self.fade:
            return
        old, new, since = self.fade
        part = (time.monotonic() - since) / self.FADE
        self.fading = part < 1
        shown = blend(old, new, part)
        if shown == self.shown:
            return
        self.shown = shown
        theme.show(shown)
        self.pane.dirty = True
        # the terminal's own background, for the whole window, translucent or not
        if shown["bg"] != theme.base["bg"]:
            sys.stdout.write((KONSOLE_BG if os.environ.get("KONSOLE_VERSION") else SET_BG) % shown["bg"])
            self.painted = True
        else:
            self.unpaint()

    def unpaint(self):  # the terminal's background as it was
        if self.painted:
            konsole = os.environ.get("KONSOLE_VERSION")
            sys.stdout.write(KONSOLE_BG % theme.base["bg"] if konsole else RESET_BG)
            self.painted = False

    def draw_band(self, m, secs, length):
        half, w = self.lay.half, self.lay.w
        if self.band == "wave":
            return DESIGNS[self.design](*self.heights, half, w, self.trail)
        artist = (m.get("xesam:artist") or [""])[0]
        self.lyrics.track(m.get("xesam:title") or "", artist, m.get("xesam:album") or "", round(length))
        return self.lyrics.draw(w, 2 * half, secs)

    def draw(self):
        lay, (name, p) = self.lay, self.player.snapshot()
        m, playing = (p["Metadata"], p.get("PlaybackStatus") == "Playing") if name else ({}, False)
        length, art, secs = (m.get("mpris:length") or 0) / 1e6, m.get("mpris:artUrl"), 0
        self.follow_cover(art)
        if name:
            secs = self.clock.read(p, m.get("mpris:trackid") or m.get("xesam:title"))
            secs = min(secs, length or secs)
        if is_spotify(name):
            left = length - secs if length else 1e9
            self.pane.queue.tick(playing_id(p), left, bool(p.get("Shuffle")), p.get("LoopStatus"), playing)
        lines, self.bars = info(name, p, secs, lay, len(self.pane.queue.items))
        lines = (lines + [""] * lay.head)[: lay.head]
        if lay.art and not self.cover.sharp:  # terminals without pictures: coloured blocks beside the text
            blocks = self.cover.blocks(art, lay.art, lay.head - 1)
            gaps = (" " * (lay.text + 2 - bare_width(text)) for text in lines[1:])
            lines[1:] = map("".join, zip(lines[1:], gaps, blocks))
        rule = theme.dim + "─" * lay.w + R
        lines += [rule, *self.draw_band(m, secs, length), rule] if lay.half else [rule]
        library = None
        if lay.box and name:
            artist = clean((m.get("xesam:artist") or [""])[0])
            self.pane.track(playing_id(p), clean(m.get("xesam:title")), artist)
            library = self.pane.draw(lay.box[2], lay.box[3], playing, lay.box[0])
        design = self.design if self.band == "wave" else None
        keys = hints(playing, lay.w, design, self.spectrum) if name else ""
        self.screen.draw([*lines, "", keys], lay, library)
        if lay.art and self.cover.sharp:
            self.cover.sync(art, lay.text + 5, 2, lay.art, lay.head - 1)

    def loop(self, fd):
        drawn = 0.0
        while not self.quit:
            fresh = self.dirty or self.listing() != self.listed
            if fresh:
                self.arrange()
            if self.cava:
                self.cava.check()
            proc = self.cava and self.cava.proc
            tick = self.STEP if self.fading else self.TICK
            ready = select.select([fd] + ([proc.stdout] if proc else []), [], [], 0 if fresh else tick)[0]
            if fd in ready:
                for k in read_keys(fd):
                    self.on_mouse(*k[1:]) if k[0] == "mouse" else self.on_key(k)
                if self.dirty:
                    continue
                fresh = True
            if proc and proc.stdout in ready and self.frame():
                fresh = True
            now = time.monotonic()
            if fresh or now - drawn >= tick:
                self.draw()
                drawn = now

    def run(self):
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)

        def resized(*_):
            self.dirty = True

        def leave(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGWINCH, resized)
        for s in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, leave)
        signal.signal(signal.SIGTSTP, self.suspend)
        self.player.start()
        sys.stdout.write(SCREEN_ON)
        try:
            tty.setcbreak(self.fd)
            detect(self.fd)
            self.loop(self.fd)
        except KeyboardInterrupt:
            pass
        finally:
            if self.cava:
                self.cava.stop()
            self.restore()

    def restore(self):  # the terminal as it was before
        try:  # fails harmlessly if the window is already gone
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
            self.cover.clear()
            self.unpaint()
            sys.stdout.write(SCREEN_OFF)
            sys.stdout.flush()
        except (OSError, termios.error):
            pass

    def suspend(self, *_):  # ctrl+z: give the terminal back as it was, and take it again after fg
        self.restore()
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTSTP)  # stopped here until fg
        signal.signal(signal.SIGTSTP, self.suspend)
        try:
            tty.setcbreak(self.fd)
            sys.stdout.write(SCREEN_ON)
            sys.stdout.flush()
        except (OSError, termios.error):
            pass
        self.dirty = True  # draw it all again
        self.shown = None  # and send the colours again, the background among them


# ---- the command line ----
def once(what):  # one line for fastfetch: 'track' or 'bar'. Empty if nothing is playing.
    name, p = pick()
    if not name or p.get("PlaybackStatus") == "Stopped":
        return ""
    m = p["Metadata"]
    if what == "track":
        icon = theme.good + ICON[True] if p.get("PlaybackStatus") == "Playing" else theme.warn + ICON[False]
        title = f"{icon} {theme.accent}{B}{fit(clean(m.get('xesam:title')) or 'Unknown', 34)}{R}"
        artist = clean(", ".join(m.get("xesam:artist") or []))
        return title + (f"{theme.dim} · {theme.second}{fit(artist, 26)}{R}" if artist else "")
    length, secs = (m.get("mpris:length") or 0) / 1e6, (p.get("Position") or 0) / 1e6
    secs = min(secs, length or secs)
    times = f"{mmss(secs)} / {mmss(length)}" if length else ""
    done = pills(round(PILLS * secs / length) if length else 0, PILLS, theme.accent)
    return f"{done}  {theme.second}{times}{R}"


def version():  # with the commit it was installed from, which install.sh notes in build.txt
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "build.txt")) as f:
            build = f.read().strip()
    except OSError:
        build = ""
    return __version__ + (f" ({build})" if build else "")


USAGE = """usage: nowplaying [option]

  (no option)         open the player
  --line track|bar    print one line about the current song, for status bars and fetch tools
  --check             show what is installed and what was found
  --version, --help
"""


def check():
    # not the path itself: it has the account's number in it, and this output ends up in bug reports
    kinds = {"/.var/": "Flatpak", "/snap/": "Snap", "/Library/": "macOS app"}
    path = database()
    library = path and next((kind for part, kind in kinds.items() if part in path), "found")
    player = (pick()[0] or "").split(".")[0]
    rows = [
        ("nowplaying", version(), ""),
        backend.found(),
        ("cava", cava.available() and "found", cava.HINT),
        ("covers", reader(), "pip install Pillow, or your package manager's python3-pillow"),
        ("cover pictures", "sharp" if Cover().sharp else "coloured blocks", ""),
        ("Spotify library", library, "install the Spotify app, log in and play something once"),
        ("player", player, backend.problem() or "nothing is running right now"),
    ]
    for what, found, hint in rows:
        if what != "cava" or not MAC:  # there is no spectrum on macOS
            print(f"{'ok' if found else '--'} {what:<16} {found or 'not found: ' + hint}")


def main():
    args = sys.argv[1:]
    needs, there, hint = backend.found()
    if (not args or args[0] == "--line") and not there:
        sys.exit(f"nowplaying needs {needs} to talk to your music player: {hint}")
    if not args:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            sys.exit("nowplaying: needs a terminal")
        App().run()
    elif args[0] == "--line" and args[1:] in (["track"], ["bar"]):
        recall()
        text = once(args[1])
        if text:
            print(text)
    elif args == ["--check"]:
        check()
    elif args == ["--version"]:
        print("nowplaying", version())
    elif args[0] in ("-h", "--help"):
        print(USAGE, end="")
    else:
        sys.exit(USAGE)
