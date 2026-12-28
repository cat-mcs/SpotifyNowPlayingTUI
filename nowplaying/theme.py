"""Colours. The terminal is asked for its background, text and 16 colours, and the greys, highlights and
gradient are worked out from those. While a song plays, its cover lends them its hue: lightness and saturation
stay the theme's, so it still looks like the theme.
"""

import colorsys
import glob
import json
import math
import os
import re
import select
import sys
import time

from .common import load_text, save_text

R, B = "\x1b[0m", "\x1b[1m"  # reset, bold

# https://catppuccin.com/palette: base, text, mauve, lavender, green, peach, overlay0, surface1, surface0,
# mantle, and the gradient of catppuccin/cava
CATPPUCCIN = {
    "mocha": "1e1e2e cdd6f4 cba6f7 b4befe a6e3a1 fab387 6c7086 45475a 313244 181825 "
    "94e2d5 89dceb 74c7ec 89b4fa cba6f7 f5c2e7 eba0ac f38ba8",
    "macchiato": "24273a cad3f5 c6a0f6 b7bdf8 a6da95 f5a97f 6e738d 494d64 363a4f 1e2030 "
    "8bd5ca 91d7e3 7dc4e4 8aadf4 c6a0f6 f5bde6 ee99a0 ed8796",
    "frappe": "303446 c6d0f5 ca9ee6 babbf1 a6d189 ef9f76 737994 51576d 414559 292c3c "
    "81c8be 99d1db 85c1dc 8caaee ca9ee6 f4b8e4 ea999c e78284",
    "latte": "eff1f5 4c4f69 8839ef 7287fd 40a02b fe640b 9ca0b0 bcc0cc ccd0da e6e9ef "
    "179299 04a5e5 209fb5 1e66f5 8839ef ea76cb e64553 d20f39",
}
NAMES = "bg text accent second good warn dim off sel sel2".split()


def fg(c):
    return "\x1b[38;2;%d;%d;%dm" % c


def bg(c):
    return "\x1b[48;2;%d;%d;%dm" % c


class Theme:
    """The colours on show, as escape codes. accent: titles and labels, second: artists, good / warn: playing
    and paused, dim: side notes and lines, off: empty bars, sel / sel2: the selected row, in use or not."""

    from_terminal = False  # the terminal told us its colours, so its background can be put back

    def __init__(self):
        self.use(catppuccin("mocha"))

    def use(self, colours):
        self.base = colours
        self.show(colours)

    def show(self, colours):
        """Colours are dicts of (r, g, b) by NAMES, with the spectrum's gradient, low to high, as 'grad'."""
        self.now = colours
        for name in NAMES:
            setattr(self, name, (bg if name.startswith("sel") else fg)(colours[name]))


def rgb(h):
    return tuple(bytes.fromhex(h))


def catppuccin(name):
    colours = [rgb(h) for h in CATPPUCCIN[name].split()]
    return dict(zip(NAMES, colours), grad=tuple(colours[len(NAMES) :]))


def mix(a, b, u):
    return tuple(round(x + (y - x) * u) for x, y in zip(a, b))


def linear(c):
    return [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in (x / 255 for x in c)]


def contrast(a, b):
    """1 = the same, 21 = black on white (WCAG)."""
    lo, hi = sorted(sum(w * v for w, v in zip((0.2126, 0.7152, 0.0722), linear(c))) for c in (a, b))
    return (hi + 0.05) / (lo + 0.05)


def readable(colour, bg, text, least):
    """The colour, moved towards the text's until it stands out from the background."""
    steps = (mix(colour, text, step / 10) for step in range(11))
    return next((c for c in steps if contrast(c, bg) >= least), text)


def same_hue(normal, bright):  # Solarized keeps greys and other hues in its bright colours
    (h1, s1, _), (h2, s2, _) = (colorsys.rgb_to_hsv(*(v / 255 for v in c)) for c in (normal, bright))
    return min(abs(h1 - h2), 1 - abs(h1 - h2)) < 0.11 and s2 >= 0.4 * s1


def derive(bg, text, ansi):
    """A theme from the terminal's background, text and {0-15: colour}, of which some may be missing."""
    for c in map(catppuccin, CATPPUCCIN):
        if (bg, text) == (c["bg"], c["text"]):
            return c  # its official shades
    if not all(i in ansi for i in range(1, 7)):
        c = catppuccin("mocha" if contrast(bg, (0, 0, 0)) < contrast(bg, (255, 255, 255)) else "latte")
        red, blue, cyan = (c["grad"][i] for i in (7, 3, 0))
        ansi = dict(enumerate((red, c["good"], c["warn"], blue, c["accent"], cyan), 1))

    def pick(i):  # the normal shade, or the bright one where that is easier to read
        shades = [ansi[i]]
        if i + 8 in ansi and same_hue(ansi[i], ansi[i + 8]):
            shades.append(ansi[i + 8])
        best = next((c for c in shades if contrast(c, bg) >= 4.5), max(shades, key=lambda c: contrast(c, bg)))
        return readable(best, bg, text, 3)

    red, green, yellow, blue, magenta, cyan = map(pick, range(1, 7))
    return dict(
        greys(bg, text),
        text=text,
        accent=magenta,
        second=blue,
        good=green,
        warn=yellow,
        sel=mix(bg, text, 0.12),
        grad=(cyan, blue, magenta, red),
    )


def greys(bg, text):
    dim = readable(mix(bg, text, 0.45), bg, text, 2.5)
    return dict(bg=bg, dim=dim, off=mix(bg, text, 0.25), sel2=mix(bg, text, 0.05))


# ---- colours from the album cover ----
# OKLab (https://bottosson.github.io/posts/oklab/) has lightness, saturation and hue as eyes see them, so one
# can change while the others stay put.
def lab(c):
    r, g, b = linear(c)
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s,
    )


def polar(L, a, b):
    return L, math.hypot(a, b), math.degrees(math.atan2(b, a)) % 360


def lch(c):
    """(lightness 0-1, chroma, hue in degrees)"""
    return polar(*lab(c))


def from_lch(L, C, H):
    """The nearest colour a screen can show: less saturated if need be."""

    def at(c):
        a, b = c * math.cos(math.radians(H)), c * math.sin(math.radians(H))
        l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
        m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
        s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3
        rgb = (
            4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
            -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
            -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s,
        )
        if min(rgb) < -0.0005 or max(rgb) > 1.0005:
            return None
        gamma = (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055 for v in rgb)
        return tuple(round(255 * min(1, max(0, v))) for v in gamma)

    if colour := at(C):
        return colour
    lo, hi = 0.0, C
    for _ in range(20):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if at(mid) else (lo, mid)
    return at(lo) or (round(255 * L),) * 3


def hues(rows):
    """The one or two main colours of a small copy of the cover, as (L, C, H): none if it is all grey."""
    bins = [[0.0] * 4 for _ in range(36)]  # by 10 degrees of hue: the weight, and weighted sums of L, a and b
    vivid = 0
    for c in (c for row in rows for c in row):
        L, a, b = lab(c)
        _, C, H = polar(L, a, b)
        if C < 0.04 or not 0.18 <= L <= 0.95:
            continue  # greys, near-black and near-white say nothing about the cover's colour
        vivid += 1
        w = C * (1.2 - abs(L - 0.65))  # what is neither dark nor pale counts most
        for i, v in enumerate((1, L, a, b)):
            bins[int(H // 10) % 36][i] += v * w
    if vivid < sum(map(len, rows)) * 0.05:
        return []
    smooth = [0.25 * bins[k - 1][0] + 0.5 * bins[k][0] + 0.25 * bins[(k + 1) % 36][0] for k in range(36)]
    peaks = [k for k in range(36) if smooth[k - 1] <= smooth[k] > smooth[(k + 1) % 36]]
    peaks.sort(key=lambda k: -smooth[k])
    first = peaks[0]
    apart = (k for k in peaks if min(abs(first - k), 36 - abs(first - k)) >= 4)  # 40 degrees at least
    second = [k for k in apart if smooth[k] >= smooth[first] * 0.18][:1]
    out = []
    for k in (first, *second):
        w, *sums = map(sum, zip(*(bins[j % 36] for j in (k - 1, k, k + 1))))
        out.append(polar(*(v / w for v in sums)))
    return out


def tint(base, found):
    """A theme in the hues() of a cover. good and warn stay, so the status still reads at a glance."""
    if not found:
        return base
    bg, text = base["bg"], base["text"]
    _, C1, H1 = found[0]
    H2 = found[1][2] if len(found) > 1 else H1 + 35
    muted = min(1, max(0.55, C1 / 0.11))

    def tone(c, H):
        L, C, _ = lch(c)
        return from_lch(L, max(C, 0.05) * muted, H)

    accent = readable(tone(base["accent"], H1), bg, text, 3)
    second = readable(tone(base["second"], H2), bg, text, 3)
    span = (H2 - H1 + 540) % 360 - 180  # the short way round, from one hue to the other
    if abs(span) < 40:
        span = -50 if span < 0 else 50
    last = len(base["grad"]) - 1
    grad = tuple(tone(c, H1 - span * 0.25 + span * 1.25 * i / last) for i, c in enumerate(base["grad"]))
    sel, sel2 = mix(base["sel"], accent, 0.12), mix(base["sel2"], accent, 0.08)
    return dict(base, accent=accent, second=second, grad=grad, sel=sel, sel2=sel2)


def tint_background(base, found):
    """tint(), and the background in the cover's hue too, as light as it was."""
    if not found:
        return base
    L, text = lch(base["bg"])[0], base["text"]
    bg = from_lch(L, 0.035 if L < 0.6 else 0.022, found[0][2])
    out = dict(tint(base, found), **greys(bg, text))
    for name in ("accent", "second", "good", "warn"):
        out[name] = readable(out[name], bg, text, 3)
    return dict(out, sel=mix(bg, mix(text, out["accent"], 0.35), 0.14))


def blend(a, b, u):
    """Part of the way from one theme to another."""
    if u >= 1 or len(a["grad"]) != len(b["grad"]):
        return b
    return dict(
        {name: mix(a[name], b[name], u) for name in NAMES},
        grad=tuple(mix(x, y, u) for x, y in zip(a["grad"], b["grad"])),
    )


# ---- asking the terminal ----
# Every terminal answers the last question, so nobody has to wait for answers that never come.
QUERY = "".join(f"\x1b]4;{i};?\x1b\\" for i in range(16)) + "\x1b]10;?\x1b\\\x1b]11;?\x1b\\\x1b[c"
DONE = re.compile(rb"\x1b\[\?[\d;]*c")
REPLY = re.compile(
    rb"\x1b\](4;)?(\d+);rgba?:([\da-fA-F]+)/([\da-fA-F]+)/([\da-fA-F]+)(?:/[\da-fA-F]+)?(?:\x07|\x1b\\)"
)


def parse(reply):
    """-> (background, text, {0-15: colour}), with None or gaps where there was no answer."""
    ansi, special = {}, {}
    for m in REPLY.finditer(reply):
        colour = tuple(round(int(v, 16) * 255 / (16 ** len(v) - 1)) for v in m.groups()[2:])
        (ansi if m[1] else special)[int(m[2])] = colour
    return special.get(11), special.get(10), ansi


def ask(fd):  # the terminal must not be echoing input
    sys.stdout.write(QUERY)
    sys.stdout.flush()
    reply, end = b"", time.monotonic() + 0.4
    while not DONE.search(reply) and (left := end - time.monotonic()) > 0:
        if select.select([fd], [], [], left)[0]:
            reply += os.read(fd, 4096)
    return parse(reply)


def konsole_scheme(bg, text):
    """Konsole (seen in 26.08) answers with its default 16 colours whatever the colour scheme is, but with the
    right background and text: so find the scheme that has those."""
    home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = [home, *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")]
    for path in (p for d in dirs for p in sorted(glob.glob(d + "/konsole/*.colorscheme"))):
        try:
            with open(path, errors="replace") as f:
                scheme = f.read()
        except OSError:
            continue
        found = re.findall(r"^\[(\w+)\]\s*(?:^(?!\[|Color=).*\n)*^Color=(\d+),(\d+),(\d+)", scheme, re.M)
        c = {name: tuple(map(int, v)) for name, *v in found}
        if (c.get("Background"), c.get("Foreground")) == (bg, text):
            names = {f"Color{i % 8}" + "Intense" * (i > 7): i for i in range(16)}
            return {i: c[name] for name, i in names.items() if name in c}
    return {}


def detect(fd):
    name = os.environ.get("NOWPLAYING_THEME", "").lower()
    if name in CATPPUCCIN:
        theme.use(catppuccin(name))
    else:
        bg, text, ansi = ask(fd)
        if not bg or not text:
            return  # no answer: stay with the default
        theme.use(derive(bg, text, konsole_scheme(bg, text) if os.environ.get("KONSOLE_VERSION") else ansi))
        theme.from_terminal = True
    save_text("theme.json", json.dumps(theme.base))  # for --line, which can't ask


def recall():
    try:
        saved = json.loads(load_text("theme.json"))
        theme.use(dict({name: tuple(saved[name]) for name in NAMES}, grad=tuple(map(tuple, saved["grad"]))))
    except (ValueError, KeyError, TypeError):
        pass


theme = Theme()
