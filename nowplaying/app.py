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

from . import __version__, cava
from .common import MAC, clean, clip, fit, load_text, mmss, save_text, width, wrap
from .designs import (
    DESIGNS,
    KEYW,
    PILLS,
    B,
    R,
    blocks,
    fg,
    key,
    saved_design,
    saved_view,
)
from .extras import Cover, Lyrics, cell_size, reader
from .library import Pane
from .player import Clock, Player, backend, is_spotify, pick, playing_id, problem
from .theme import blend, detect, glow, mix, recall, theme, tint


def colours():  # the escape codes the library and the lyrics are drawn with
    bg = lambda c: "\x1b[48;2;%d;%d;%dm" % c
    t = theme
    return dict(
        R=R,
        B=B,
        mauve=fg(t.accent),
        lav=fg(t.second),
        text=fg(t.text),
        dim=fg(t.dim),
        green=fg(t.good),
        off=fg(t.off),
        line=fg(t.dim),
        sel=bg(t.sel),
        sel2=bg(t.sel2),
    )


# ---- layout ----
class Layout:
    """Sizes for the current window. box = (column, row, width, height) of the library, or None."""

    def __init__(self, band, listing):
        cols, full = shutil.get_terminal_size()
        self.cols, self.full = cols, full = cols or 80, full or 24  # some consoles report 0 x 0
        self.rows, self.w, self.box = full, max(20, cols - 4), None
        # No band (lyrics hidden, and no spectrum): the track info needs only its own rows, so it goes across
        # the top and the library takes the rest of the window. Too short for that: beside it, as usual.
        stacked = listing and not band and full >= 28 and cols >= 44
        if stacked:
            head = 11 if full >= 50 else 9 if full >= 36 else 6
            self.rows = head + 3  # the info, a rule, a blank line and the keys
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
            head = 11 if self.rows >= 40 else 9 if self.rows >= 26 else 6 if self.rows >= 20 else 4
        self.head = head
        cw, ch = cell_size()
        self.art = -(-(self.head - 1) * ch // cw)  # columns for a square cover, right of the track info
        room = min(self.w, 100) if stacked else self.w  # across a wide window: the cover beside the text
        if self.head < 6 or room - self.art - 2 < 42:
            self.art = 0
        self.text = room - (self.art + 2 if self.art else 0)
        self.half = (
            max(0, (self.rows - self.head - 4) // 2) if band else 0
        )  # band rows above / below its centre line
        self.chars = min(256, self.w)


def info(svc, p, secs, lay, design, queued=0, spectrum=True):
    # -> (lines, key hints, {line number: (bar name, its length)})
    w = lay.text
    div = fg(theme.dim) + "─" * lay.w + R
    vw = max(8, w - KEYW)
    if not svc:
        hint = problem() or "start %s and press play" % ("Spotify or Music" if MAC else "Spotify")
        lines = [div, key("Music") + fg(theme.dim) + "Nothing playing" + R]
        lines += [key("") + fg(theme.dim) + part + R for part in wrap(hint, max(8, w - KEYW))[:3]]
        return lines, "", {}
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
    icon = fg(theme.good) + "󰐊" if playing else fg(theme.warn) + "󰏤"
    on = lambda yes, s: fg(theme.second if yes else theme.dim) + s + R
    track = key("Track") + fg(theme.accent) + B + fit(title, vw) + R
    by = key("Artist") + fg(theme.second) + fit(artist, vw) + R
    at = (
        key("Time")
        + blocks(round(pills * secs / length) if length else 0, pills, theme.accent)
        + "  "
        + fg(theme.second)
        + times
        + R
    )
    if lay.head == 4:
        lines = [div, track, by, at]
    else:
        notes = [svc.split(".")[3]] + [  # what doesn't fit is left out, last first
            n
            for n in (
                "shuffle" if p.get("Shuffle") else "",
                {"Track": "repeat song", "Playlist": "repeat all"}.get(loop, ""),
                "%d queued" % queued if queued else "",
            )
            if n
        ]
        room = max(1, w - KEYW - 2 - len(status))
        while len(notes) > 1 and len(" · " + " · ".join(notes)) > room:
            notes.pop()
        lines = [
            div,
            key("Status")
            + icon
            + " "
            + status.lower()
            + R
            + fg(theme.dim)
            + fit(" · " + " · ".join(notes), room)
            + R,
            track,
            by,
            key("Album") + fg(theme.dim) + fit(clean(m.get("xesam:album")), vw) + R,
            at,
        ]
    bars = {lines.index(at): ("time", pills)}
    if lay.head >= 9:
        lines.append(
            key("Volume")
            + (
                blocks(round(pills * min(1, vol)), pills, theme.second)
                + "  "
                + fg(theme.second)
                + "%d%%" % round(vol * 100)
                if vol is not None
                else fg(theme.dim) + "--"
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
    hints = ("y lyrics", ", . seek", "- = vol", "c colours")
    if spectrum and not design:
        hints = ("v spectrum",) + hints
    for hint in hints:  # as many as fit
        if len(keys) + 3 + len(hint) > lay.w:
            break
        keys += "   " + hint
    return lines, fg(theme.dim) + fit(keys, lay.w) + R, bars


# ---- screen ----
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Screen:
    """Writes only the lines that changed."""

    def __init__(self):
        self.last = {}

    def wipe(self):
        self.last.clear()
        sys.stdout.write("\x1b[2J")  # goes out together with the next draw

    def draw(self, lines, lay, library, paint=None):  # paint: {row: colour} for the background of those rows
        buf = []
        for i in range(lay.full if lay.side else lay.rows):
            l = "  " + lines[i] if i < len(lines) and lines[i] else ""
            bg = paint.get(i) if paint else None
            if self.last.get(i) == (l, bg):
                continue
            self.last[i] = l, bg
            # beside the library, pad with spaces: erasing would go to the window's edge
            end = "\x1b[K"
            if lay.side:
                room, used = lay.box[0] - 2, width(ANSI.sub("", l))
                if used > room:  # never draw over the library
                    l, used = clip(l, room) + R, room
                end = " " * (room - used)
            if bg:  # every reset in the row sets it again
                code = "\x1b[48;2;%d;%d;%dm" % bg
                l, end = code + l.replace(R, R + code), end + R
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
    "\x1b[27u": "esc",
    "\r": "enter",
    "\n": "enter",
    "\t": "tab",
    "\x7f": "backspace",
    "\b": "backspace",
}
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
    return "\x1b[%s;%du" % (m[1], mods + 1) if mods else "\x1b[%su" % m[1]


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
TINTS = "cover", "glow", "off"  # what c goes through: the cover's hue, also on the background, none


class App:
    TICK = 0.1  # seconds between looks when no spectrum frame arrives
    FADE, STEP = 0.5, 0.03  # colours follow a new cover over FADE seconds, a step every STEP

    def __init__(self):
        self.colours = colours()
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
        self.tinting = {"off": "off", "glow": "glow"}.get(load_text("tint"), "cover")  # one of TINTS
        self.wanted = self.fade = self.shown = None  # see follow_cover()
        self.fading = self.painted = False  # painted: the terminal's background is ours
        self.dirty = True  # the layout must be worked out again
        self.quit = False
        self.cava = None
        self.bars = {}

    def listing(self):
        return self.show and is_spotify(self.player.cur[0])

    def set_view(self, name):
        self.view = name
        save_text("view", name)
        self.dirty = True

    def arrange(self):  # after a resize, or a change of what's shown
        self.dirty = False
        self.listed = self.listing()
        self.band = self.view if self.view != "wave" else "wave" if self.spectrum else None
        self.lay = lay = Layout(self.band, self.listed)
        if not lay.box:
            self.pane.stop_typing()  # or what was typed would reach the player's keys: q, space, n…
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
        if k == "suspend":  # ctrl+z, from a terminal with the keyboard protocol
            os.kill(os.getpid(), signal.SIGTSTP)  # to suspend(), as from any other terminal
            return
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
            if self.view == "wave" and k != "v":
                self.design = (self.design + (-1 if k == "|" else 1)) % len(DESIGNS)
                save_text("design", DESIGNS[self.design]["name"])
            self.set_view("wave")
        elif k == "y":
            self.set_view("wave" if self.view == "lyrics" else "lyrics")  # again: back to the spectrum
        elif k == "c":  # the background only where the terminal said what it was, so it can be put back
            modes = [t for t in TINTS if t != "glow" or theme.from_terminal]
            now = self.tinting if self.tinting in modes else "cover"  # a glow it can't show is shown as cover
            self.tinting = modes[(modes.index(now) + 1) % len(modes)]
            save_text("tint", self.tinting)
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
        return self.lyrics.draw(lay.chars, n, self.colours, secs)

    def follow_cover(self, url):  # the theme, tinted by the playing song's cover, fading to each new one
        mode = "cover" if self.tinting == "glow" and not theme.from_terminal else self.tinting
        key = (url if mode != "off" else None, mode, id(theme.base))
        if key != self.wanted:
            known, found = self.cover.tint(key[0]) if key[0] else (True, [])
            if known:  # else keep the colours of the last cover while this one loads
                want = (glow if mode == "glow" else tint)(theme.base, found)
                self.wanted = key
                self.fade = (self.shown or theme.base, want, time.monotonic())
        if not self.fade:
            return
        start, end, at = self.fade
        u = (time.monotonic() - at) / self.FADE
        self.fading = u < 1
        shown = blend(start, end, u)
        if shown != self.shown:
            self.shown = shown
            theme.show(shown)
            self.colours = colours()
            for k in ("cg", "cgr", "tc"):  # the spectrum's colours, kept by its designs
                self.memo.pop(k, None)
            self.pane.cache.clear()
            if shown["bg"] != theme.base["bg"]:  # glow: the whole window's background follows the cover
                sys.stdout.write(SET_BG % shown["bg"])
                self.painted = True
            elif self.painted:
                self.unpaint()

    def unpaint(self):  # the terminal's background as it was
        if self.painted:
            sys.stdout.write(RESET_BG)
            self.painted = False

    def glow_rows(self):  # glow: {row: background}, the cover's colour fading out down the song's details
        top = self.shown and self.shown.get("glow")
        if not top or top == self.shown["bg"]:
            return None
        return {i: mix(top, self.shown["bg"], i / self.lay.head) for i in range(self.lay.head)}

    def draw(self):
        lay = self.lay
        svc, p = self.player.snapshot()
        m = p["Metadata"] if svc else {}
        self.follow_cover(m.get("mpris:artUrl") if svc else None)
        secs = 0
        if svc:
            secs = self.clock.read(p, m.get("mpris:trackid") or m.get("xesam:title"))
            length = (m.get("mpris:length") or 0) / 1e6
            if length:
                secs = min(secs, length)
            if is_spotify(svc):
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
            self.spectrum,
        )
        lines = (head + [""] * lay.head)[: lay.head]
        if lay.art and not self.cover.sharp:  # terminals without pictures: coloured blocks beside the text
            art = self.cover.blocks(m.get("mpris:artUrl"), lay.art, lay.head - 1)
            lines = lines[:1] + [
                l + " " * (lay.text + 2 - width(ANSI.sub("", l))) + a for l, a in zip(lines[1:], art)
            ]
        if lay.half:
            rule = fg(theme.dim) + "─" * lay.chars + R
            lines += [rule, *self.draw_band(p, m, secs), rule]
        else:
            lines.append(fg(theme.dim) + "─" * lay.w + R)
        library = None
        if lay.box and svc:
            self.pane.track(playing_id(p), clean(m.get("xesam:title")))
            library = self.pane.draw(
                lay.box[2], lay.box[3], self.colours, p.get("PlaybackStatus") == "Playing", lay.box[0]
            )
        self.screen.draw(lines + ["", keys], lay, library, self.glow_rows())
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
        fd = self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(fd)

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
            tty.setcbreak(fd)
            detect(fd)
            self.colours = colours()
            self.loop(fd)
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


def once(what):  # one line for fastfetch: 'track' or 'bar'. Empty if nothing is playing.
    svc, p = pick()
    if not svc or p.get("PlaybackStatus") == "Stopped":
        return ""
    m = p["Metadata"]
    if what == "track":
        icon = fg(theme.good) + "󰐊" if p.get("PlaybackStatus") == "Playing" else fg(theme.warn) + "󰏤"
        artist = clean(", ".join(m.get("xesam:artist") or []))
        return (
            icon
            + " "
            + fg(theme.accent)
            + B
            + fit(clean(m.get("xesam:title")) or "Unknown", 34)
            + R
            + (fg(theme.dim) + " · " + fg(theme.second) + fit(artist, 26) + R if artist else "")
        )
    length = (m.get("mpris:length") or 0) / 1e6
    secs = (p.get("Position") or 0) / 1e6
    if length:
        secs = min(secs, length)
    return (
        blocks(round(PILLS * secs / length) if length else 0, PILLS, theme.accent)
        + "  "
        + fg(theme.second)
        + (mmss(secs) + " / " + mmss(length) if length else "")
        + R
    )


def version():  # with the commit it was installed from, which install.sh notes in build.txt
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "build.txt")) as f:
            build = f.read().strip()
    except OSError:
        build = ""
    return __version__ + (" (%s)" % build if build else "")


USAGE = """usage: nowplaying [option]

  (no option)         open the player
  --line track|bar    print one line about the current song, for status bars and fetch tools
  --check             show what is installed and what was found
  --version, --help
"""


def check():
    from . import spotify_db

    path = spotify_db.database()
    # not the path itself: it has the account's number in it, and this output ends up in bug reports
    db = path and next(
        (
            n
            for part, n in (("/.var/", "Flatpak"), ("/snap/", "Snap"), ("/Library/", "macOS app"))
            if part in path
        ),
        "found",
    )
    svc = pick()[0]
    rows = (
        ("nowplaying", version(), ""),
        backend.found(),
        *(() if MAC else (("cava", cava.available(), cava.HINT),)),  # no spectrum on macOS
        ("covers", reader(), "pip install Pillow, or your package manager's python3-pillow"),
        ("cover pictures", "sharp" if Cover().sharp else "coloured blocks", ""),
        ("Spotify library", db, "install the Spotify app, log in and play something once"),
        ("player", svc and svc.split(".")[3], problem() or "nothing is running right now"),
    )
    for name, found, hint in rows:
        print("%s %-16s %s" % ("ok" if found else "--", name, found or "not found: " + hint))


def main(args=None):
    args = sys.argv[1:] if args is None else args
    if (not args or args[0] == "--line") and not backend.found()[1]:
        name, _, hint = backend.found()
        sys.exit("nowplaying needs %s to talk to your music player: %s" % (name, hint))
    if not args:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            sys.exit("nowplaying: needs a terminal")
        App().run()
    elif args[0] == "--line" and args[1:] in (["track"], ["bar"]):
        recall()
        out = once(args[1])
        if out:
            print(out)
    elif args == ["--check"]:
        check()
    elif args == ["--version"]:
        print("nowplaying", version())
    elif args[0] in ("-h", "--help"):
        print(USAGE, end="")
    else:
        sys.exit(USAGE)
