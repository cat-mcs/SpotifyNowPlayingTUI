"""Colours: those of the terminal it runs in. The terminal is asked for its background, text and 16 colours, and
everything else (greys, highlights, the spectrum's gradient) is worked out from them. NOWPLAYING_THEME overrides it.
"""

import colorsys
import glob
import json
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

    def __init__(self):
        self.__dict__.update(catppuccin("mocha"))

    def use(self, colours):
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
    for step in range(11):
        c = mix(colour, text, step / 10)
        if contrast(c, bg) >= least:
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
    theme.use(colours)
    save_text("theme.json", json.dumps(colours))  # for --line, which cannot ask


def recall():
    try:
        c = json.loads(load_text("theme.json"))
        theme.use({k: [tuple(x) for x in c[k]] if k == "grad" else tuple(c[k]) for k in (*NAMES, "grad")})
    except (ValueError, KeyError, TypeError):
        pass


theme = Theme()
