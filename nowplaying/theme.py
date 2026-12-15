"""Colours: those of the terminal it runs in. The terminal is asked for its background, text and 16 colours, and
everything else (greys, highlights, the spectrum's gradient) is worked out from them. NOWPLAYING_THEME overrides it.
While a song plays, the main hue of its cover tints them (tint()): the hue is the cover's, the lightness and
saturation stay the theme's, so it still looks like the theme. glow() also shifts the background towards the cover.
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


def rgb(h):
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


# https://catppuccin.com/palette, recognised by background and text so that each shade is the official one.
# In order: base, text, mauve, lavender, green, peach, overlay0, surface1, surface0, mantle,
# then the gradient of catppuccin/cava: teal, sky, sapphire, blue, mauve, pink, maroon, red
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


class Theme:
    """accent: titles and labels, second: artists, dim: side notes and lines, off: empty bars,
    sel / sel2: the selected row in the column in use / the other one, grad: the spectrum, low to high."""

    from_terminal = False  # the colours are the terminal's own answer, so its background is known

    def __init__(self):
        self.use(catppuccin("mocha"))

    def use(self, colours):  # the terminal's own colours
        self.base = colours
        self.show(colours)

    def show(self, colours):  # what the screen shows: the base, or the base tinted by a cover
        self.__dict__.update(colours)


def catppuccin(name):
    c = [rgb(h) for h in CATPPUCCIN[name].split()]
    return dict(zip(NAMES, c), grad=c[len(NAMES) :])


def mix(a, b, u):
    return tuple(round(x + (y - x) * u) for x, y in zip(a, b))


def contrast(a, b):  # 1 = the same, 21 = black on white (WCAG)
    def light(c):
        r, g, b = (
            (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4) for v in (x / 255 for x in c)
        )
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    hi, lo = sorted((light(a), light(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def readable(colour, bg, text, least):  # shifted towards the text colour until it can be read
    return readable_on(colour, (bg,), text, least)


def readable_on(colour, bgs, text, least):  # the same, on each of these backgrounds
    for step in range(11):
        c = mix(colour, text, step / 10)
        if all(contrast(c, bg) >= least for bg in bgs):
            return c
    return text


def same_hue(normal, bright):  # Solarized keeps greys and other hues in its bright colours
    (h1, s1, _), (h2, s2, _) = (colorsys.rgb_to_hsv(*(v / 255 for v in c)) for c in (normal, bright))
    return min(abs(h1 - h2), 1 - abs(h1 - h2)) < 0.11 and s2 >= 0.4 * s1


def derive(bg, text, ansi):  # ansi: {0-15: colour}, possibly incomplete
    for name in CATPPUCCIN:
        c = catppuccin(name)
        if (bg, text) == (c["bg"], c["text"]):
            return c
    if not all(i in ansi for i in range(1, 7)):  # background known, colours not: borrow them
        c = catppuccin("mocha" if contrast(bg, (0, 0, 0)) < contrast(bg, (255, 255, 255)) else "latte")
        ansi = dict(
            zip(
                (1, 2, 3, 4, 5, 6),
                (c["grad"][7], c["good"], c["warn"], c["grad"][3], c["accent"], c["grad"][0]),
            )
        )

    def hue(i):  # the normal shade, or the bright one where that is easier to read
        both = [ansi[i]] + [c for c in (ansi.get(i + 8),) if c and same_hue(ansi[i], c)]
        best = next((c for c in both if contrast(c, bg) >= 4.5), max(both, key=lambda c: contrast(c, bg)))
        return readable(best, bg, text, 3)

    red, green, yellow, blue, magenta, cyan = (hue(i) for i in range(1, 7))
    return dict(
        bg=bg,
        text=text,
        accent=magenta,
        second=blue,
        good=green,
        warn=yellow,
        dim=readable(mix(bg, text, 0.45), bg, text, 2.5),
        off=mix(bg, text, 0.25),
        sel=mix(bg, text, 0.12),
        sel2=mix(bg, text, 0.05),
        grad=[cyan, blue, magenta, red],
    )


# ---- colours from the album cover ----
# OKLab (https://bottosson.github.io/posts/oklab/): lightness, saturation (chroma) and hue as eyes see them, so a
# hue can change while lightness and saturation stay put.
def lab(c):
    r, g, b = ((v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4) for v in (x / 255 for x in c))
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s,
    )


def lch(c):  # -> (lightness 0-1, chroma, hue in degrees)
    L, a, b = lab(c)
    return L, math.hypot(a, b), math.degrees(math.atan2(b, a)) % 360


def from_lch(L, C, H):  # the nearest colour a screen can show: less saturated if need be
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
        if any(v < -0.0005 or v > 1.0005 for v in rgb):
            return None
        return tuple(
            round(
                255 * min(1, max(0, 12.92 * v if v <= 0.0031308 else 1.055 * max(v, 0) ** (1 / 2.4) - 0.055))
            )
            for v in rgb
        )

    got = at(C)
    if got:
        return got
    lo, hi = 0.0, C
    for _ in range(20):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if at(mid) else (lo, mid)
    return at(lo) or (round(255 * L),) * 3


def hues(
    rows,
):  # rows of (r, g, b), a small copy of the cover -> its main vivid colours as (L, C, H), first first
    weight, sums, vivid, total = [0.0] * 36, [[0.0, 0.0, 0.0] for _ in range(36)], 0, 0
    for row in rows:
        for c in row:
            total += 1
            L, a, b = lab(c[:3])
            C = math.hypot(a, b)
            if C < 0.04 or L < 0.18 or L > 0.95:
                continue  # greys, near-black and near-white say nothing about the cover's colour
            vivid += 1
            k = int(math.degrees(math.atan2(b, a)) % 360 // 10) % 36
            w = C * (1.2 - abs(L - 0.65))  # vivid, and neither dark nor pale, counts most
            weight[k] += w
            sums[k][0] += L * w
            sums[k][1] += a * w
            sums[k][2] += b * w
    if vivid < total * 0.05:
        return []  # black and white: nothing to take
    smooth = [0.25 * weight[k - 1] + 0.5 * weight[k] + 0.25 * weight[(k + 1) % 36] for k in range(36)]
    peaks = sorted(
        (
            k
            for k in range(36)
            if smooth[k] > 0 and smooth[k] >= smooth[k - 1] and smooth[k] > smooth[(k + 1) % 36]
        ),
        key=lambda k: -smooth[k],
    )
    kept = []
    for k in peaks:
        if smooth[k] < smooth[peaks[0]] * 0.18:
            break
        if all(min(abs(j - k), 36 - abs(j - k)) >= 4 for j in kept):  # 40 degrees apart at least
            kept.append(k)
    out = []
    for k in kept[:2]:
        w = sum(weight[j % 36] for j in (k - 1, k, k + 1))
        L, a, b = (sum(sums[j % 36][i] for j in (k - 1, k, k + 1)) / w for i in range(3))
        out.append((L, math.hypot(a, b), math.degrees(math.atan2(b, a)) % 360))
    return out


def tint(base, found):  # base: a theme's colours; found: hues() of a cover -> base, in the cover's hues
    if not found:
        return base
    L1, C1, H1 = found[0]
    H2 = found[1][2] if len(found) > 1 else H1 + 35
    k = min(1, max(0.55, C1 / 0.11))  # a muted cover makes muted colours

    def tone(c, H):  # this colour of the theme, at the cover's hue
        L, C, _ = lch(c)
        return from_lch(L, max(C, 0.05) * k, H)

    bg, text = base["bg"], base["text"]
    accent = readable(tone(base["accent"], H1), bg, text, 3)
    second = readable(tone(base["second"], H2), bg, text, 3)
    span = (H2 - H1 + 540) % 360 - 180  # the short way round, from one hue to the other
    if abs(span) < 40:
        span = -50 if span < 0 else 50
    n = len(base["grad"])
    grad = [tone(g, H1 - span * 0.25 + span * 1.25 * i / (n - 1)) for i, g in enumerate(base["grad"])]
    sel, sel2 = mix(base["sel"], accent, 0.12), mix(base["sel2"], accent, 0.08)
    # good and warn (playing, paused) keep their colours, so the status still reads at a glance
    return dict(base, accent=accent, second=second, grad=grad, sel=sel, sel2=sel2)


def glow(base, found):  # tint(), on a background shifted towards the cover, with a glow behind the song
    t = tint(base, found)
    if not found:
        return t
    L, _, _ = lch(base["bg"])
    dark = L < 0.6
    bg = from_lch(L, 0.035 if dark else 0.022, found[0][2])  # as light as the theme's: only the hue moves
    top = mix(bg, from_lch(*found[0]), 0.3 if dark else 0.24)  # the glow's brightest row, at the top
    text = base["text"]
    on = lambda c, least: readable_on(c, (bg, top), text, least)  # readable on the glow and below it
    out = dict(t, bg=bg, glow=top, accent=on(t["accent"], 3), second=on(t["second"], 3))
    out.update(good=on(t["good"], 3), warn=on(t["warn"], 3), dim=on(mix(bg, text, 0.45), 2.5))
    out.update(off=mix(bg, text, 0.25), sel2=mix(bg, text, 0.05))
    out["sel"] = mix(bg, mix(text, out["accent"], 0.35), 0.14)
    return out


def blend(a, b, u):  # part of the way from one set of colours to another, for a fade
    if u >= 1 or len(a["grad"]) != len(b["grad"]):
        return b
    out = {k: mix(a[k], b[k], u) for k in NAMES}
    out["grad"] = [mix(x, y, u) for x, y in zip(a["grad"], b["grad"])]
    out["glow"] = mix(a.get("glow", a["bg"]), b.get("glow", b["bg"]), u)
    return out


# ---- asking the terminal ----
QUERY = "".join("\x1b]4;%d;?\x1b\\" % i for i in range(16)) + "\x1b]10;?\x1b\\\x1b]11;?\x1b\\\x1b[c"
REPLY = re.compile(
    rb"\x1b\](?:4;)?(\d+);rgba?:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)(?:/[0-9a-fA-F]+)?(?:\x07|\x1b\\)"
)
DONE = re.compile(
    rb"\x1b\[\?[\d;]*c"
)  # every terminal answers the last question, so nobody waits for the others


def parse(reply):  # -> (background, text, {0-15: colour}); None where there was no answer
    got = {}
    for m in REPLY.finditer(reply):
        kind = "ansi" if m[0].startswith(b"\x1b]4;") else "special"
        got[kind, int(m[1])] = tuple(round(int(v, 16) * 255 / (16 ** len(v) - 1)) for v in m.groups()[1:])
    ansi = {i: c for (kind, i), c in got.items() if kind == "ansi"}
    return got.get(("special", 11)), got.get(("special", 10)), ansi


def ask(fd, wait=0.4):  # the terminal must not be echoing input
    sys.stdout.write(QUERY)
    sys.stdout.flush()
    reply, end = b"", time.monotonic() + wait
    while not DONE.search(reply) and (left := end - time.monotonic()) > 0:
        if select.select([fd], [], [], left)[0]:
            reply += os.read(fd, 4096)
    return parse(reply)


def konsole_scheme(bg, text):
    """Konsole (seen in 26.08) answers with its default 16 colours whatever the colour scheme is, but with the right
    background and text: so find the scheme that has those."""
    home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = [home] + (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    for path in (p for d in dirs for p in sorted(glob.glob(os.path.join(d, "konsole/*.colorscheme")))):
        try:
            with open(path, errors="replace") as f:
                found = re.findall(
                    r"^\[(\w+)\]\s*(?:^(?!\[|Color=).*\n)*^Color=(\d+),(\d+),(\d+)", f.read(), re.M
                )
        except OSError:
            continue
        c = {name: tuple(map(int, v)) for name, *v in found}
        if (c.get("Background"), c.get("Foreground")) == (bg, text):
            return {i + 8 * bright: c[key] for i in range(8) for bright in (0, 1)
                    if (key := "Color%d%s" % (i, "Intense" * bright)) in c}  # fmt: skip
    return {}


def detect(fd):
    name = os.environ.get("NOWPLAYING_THEME", "").lower()
    if name in CATPPUCCIN:
        colours = catppuccin(name)
    else:
        bg, text, ansi = ask(fd)
        if not bg or not text:
            return  # no answer: stay with the default
        if os.environ.get("KONSOLE_VERSION"):
            ansi = konsole_scheme(bg, text)
        colours = derive(bg, text, ansi)
        theme.from_terminal = True
    theme.use(colours)
    save_text("theme.json", json.dumps(colours))  # for --line, which cannot ask


def recall():
    try:
        c = json.loads(load_text("theme.json"))
        theme.use({k: [tuple(x) for x in c[k]] if k == "grad" else tuple(c[k]) for k in (*NAMES, "grad")})
    except (ValueError, KeyError, TypeError):
        pass


theme = Theme()
