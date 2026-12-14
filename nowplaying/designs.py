# Colours, the pill bars and the visualiser designs. Catppuccin Mocha.
from collections import deque

from .common import load_text

MAUVE, LAV, BLUE, GREEN = (203, 166, 247), (180, 190, 254), (137, 180, 250), (166, 227, 161)
TEXT, DIM, EMPTY, PEACH = (205, 214, 244), (108, 112, 134), (69, 71, 90), (250, 179, 135)
R, B = "\x1b[0m", "\x1b[1m"


def fg(c):
    return "\x1b[38;2;%d;%d;%dm" % c


# The track info: grey dividers, a label column, pill bars.
LINE = (108, 112, 134)
KEYW, PILLS = 10, 32


def blocks(n, total, on):
    return fg(on) + "■" * n + fg(EMPTY) + "□" * (total - n) + R


def key(name):
    return fg(MAUVE) + name.ljust(KEYW) + R


# ---- band designs: v or \\ cycles forward, | back. All fill the same band (2*half rows x chars cols). ----
# Each design: n(chars, H) bars to ask cava for, maxv(half) cava's height range, stereo,
# optional feed(st, top, bot) on each new cava frame, and draw(...) -> H strings.
def levels(H):
    return [fg(wavegrad(i / max(1, H - 1))) for i in range(H)]  # index 0 = bottom row


def col_grad(chars, st):
    if st.get("cg", (0,))[0] != chars:
        st["cg"] = (chars, [fg(wavegrad(c / max(1, chars - 1))) for c in range(chars)])
    return st["cg"][1]


GRAD = [
    (148, 226, 213),
    (137, 220, 235),
    (116, 199, 236),
    (137, 180, 250),
    (203, 166, 247),
    (245, 194, 231),
    (235, 160, 172),
    (243, 139, 168),
]  # as in catppuccin/cava


def wavegrad(t):
    t *= len(GRAD) - 1
    i = min(int(t), len(GRAD) - 2)
    u = t - i
    return tuple(round(a + (b - a) * u) for a, b in zip(GRAD[i], GRAD[i + 1]))


FILL = [
    [
        chr(
            0x2800
            + sum(([0x40, 0x04, 0x02, 0x01][d] if up else [0x01, 0x02, 0x04, 0x40][d]) for d in range(l))
            + sum(([0x80, 0x20, 0x10, 0x08][d] if up else [0x08, 0x10, 0x20, 0x80][d]) for d in range(r))
        )
        if l or r
        else " "
        for l in range(5)
        for r in range(5)
    ]
    for up in (False, True)
]  # braille cell with l and r dots lit: FILL[up][l * 5 + r]


def d_wave(top, bot, half, chars, st):  # the original: mirrored, coloured by height
    def side(vals, up):  # rows from the centre outwards
        vals = (vals + [0] * (2 * chars))[: 2 * chars]
        glyph = FILL[up]
        out = []
        for r in range(half):
            lit = [0 if v <= r * 4 else 4 if v >= r * 4 + 4 else v - r * 4 for v in vals]
            out.append(
                fg(wavegrad(r / max(1, half - 1)))
                + "".join([glyph[a * 5 + b] for a, b in zip(lit[::2], lit[1::2])])
                + R
            )
        return out

    return side(top, True)[::-1] + side(bot, False)


def d_led(top, bot, half, chars, st):  # segmented meter, same pills as the Time bar
    H = 2 * half
    lv = levels(H)
    off = fg(EMPTY) + "·"
    out = []
    for row in range(H):
        need = H - row
        on = lv[need - 1] + "■"
        s = []
        for c in range(chars):
            if c & 1:
                s.append(" ")
                continue
            v = top[c >> 1] if (c >> 1) < len(top) else 0
            s.append(on if v >= need else off)
        out.append("".join(s) + R)
    return out


# ---- lattice family: a path that walks a grid along its edges, following the spectrum ----
# Each builder returns the design fields (stereo, n, maxv, draw, feed) for one variant.
def lat_rows(H, ly):
    return (H - 1) // ly + 1  # node rows, bottom row included


def lat_cols(chars, lx):
    return (chars + lx - 1) // lx


def lat_levels(top, NR, NC):
    return [max(0, min(NR - 1, top[j] - 1)) if j < len(top) else 0 for j in range(NC)]


def lat_grid(H, chars, lx, ly, node="·"):
    NR, NC = lat_rows(H, ly), lat_cols(chars, lx)
    cell = [[" "] * chars for _ in range(H)]
    tag = [[None] * chars for _ in range(H)]
    for lv in range(NR):
        for j in range(NC):
            cell[H - 1 - ly * lv][j * lx] = node
    return NR, NC, cell, tag


def lat_walk(levels, H, chars, lx, ly, cell, tag, t=0, node="●"):
    row_of = lambda lv: H - 1 - ly * lv
    for j, cur in enumerate(levels):
        x = j * lx
        prev = levels[j - 1] if j else cur
        lo, hi = min(prev, cur), max(prev, cur)
        for lv in range(lo, hi + 1):  # vertical run up/down this lattice column
            r = row_of(lv)
            cell[r][x] = node
            tag[r][x] = t
            if lv < hi:
                for k in range(1, ly):
                    cell[r - k][x] = "│"
                    tag[r - k][x] = t
        if j + 1 < len(levels):  # then one step right along the lattice
            r = row_of(cur)
            for k in range(1, lx):
                if x + k < chars:
                    cell[r][x + k] = "─"
                    tag[r][x + k] = t


def lat_paint(cell, tag, colour):  # colour(tag, r, c) -> escape; tag None = background
    out = []
    for r, row in enumerate(cell):
        s, last = [], None
        for c, ch in enumerate(row):
            if ch != " ":
                e = colour(tag[r][c], r, c)
                if e != last:
                    s.append(e)
                    last = e
            s.append(ch)
        out.append("".join(s) + R)
    return out


def lat_rgb(chars, st):  # raw gradient colours, for blending
    if st.get("cgr", (0,))[0] != chars:
        st["cgr"] = (chars, [wavegrad(c / max(1, chars - 1)) for c in range(chars)])
    return st["cgr"][1]


def mix(a, b, u):
    return tuple(round(x + (y - x) * u) for x, y in zip(a, b))


def lattice_fill(lx, ly):  # '●─' path over a dot grid, nodes under the path lit by height
    def draw(top, bot, half, chars, st):
        H = 2 * half
        NR, NC, cell, tag = lat_grid(H, chars, lx, ly)
        lv_ = lat_levels(top, NR, NC)
        for j, cur in enumerate(lv_):
            for lv in range(cur):
                r = H - 1 - ly * lv
                cell[r][j * lx] = "•"
                tag[r][j * lx] = 1
        lat_walk(lv_, H, chars, lx, ly, cell, tag)
        cg = col_grad(chars, st)
        dim = fg(EMPTY)
        lv = levels(H)
        return lat_paint(cell, tag, lambda t, r, c: dim if t is None else cg[c] if t == 0 else lv[H - 1 - r])

    return dict(
        stereo=False, n=lambda c, H: lat_cols(c, lx), maxv=lambda half: lat_rows(2 * half, ly), draw=draw
    )


TRAIL = 6


def lattice_trail(lx, ly):  # '●─' path over a dot grid, the last few paths fading behind
    def feed(st, top, bot):
        h = st.get("trail")
        if h is None:
            h = st["trail"] = deque(maxlen=TRAIL)
        st["tf"] = st.get("tf", 0) + 1
        if st["tf"] % 3 == 0:
            h.appendleft(list(top))  # ~20 snapshots a second

    def draw(top, bot, half, chars, st):
        H = 2 * half
        NR, NC, cell, tag = lat_grid(H, chars, lx, ly)
        hist = list(st.get("trail") or [])
        for age in range(len(hist), 0, -1):  # oldest first, so newer paths draw over it
            lat_walk(lat_levels(hist[age - 1], NR, NC), H, chars, lx, ly, cell, tag, t=age)
        lat_walk(lat_levels(top, NR, NC), H, chars, lx, ly, cell, tag, t=0)
        if st.get("tc", (0,))[0] != chars:
            rgb = lat_rgb(chars, st)
            st["tc"] = (chars, [[fg(mix(c, EMPTY, a / (TRAIL + 1))) for c in rgb] for a in range(TRAIL + 1)])
        tc = st["tc"][1]
        dim = fg(EMPTY)
        return lat_paint(cell, tag, lambda t, r, c: dim if t is None else tc[t][c])

    return dict(
        stereo=False,
        n=lambda c, H: lat_cols(c, lx),
        maxv=lambda half: lat_rows(2 * half, ly),
        draw=draw,
        feed=feed,
    )


WAVE_MAX = lambda half: half * 4
DESIGNS = [
    dict(name="stereo", stereo=True, n=lambda c, H: c * 2, maxv=WAVE_MAX, draw=d_wave),
    dict(name="led", stereo=False, n=lambda c, H: (c + 1) // 2, maxv=lambda half: half * 2, draw=d_led),
    dict(name="lattice-fill", **lattice_fill(2, 1)),
    dict(name="lattice-trail", **lattice_trail(2, 1)),
]


def saved_design():
    name = load_text("design")
    return next((i for i, d in enumerate(DESIGNS) if d["name"] == name), 0)


def saved_view():
    name = load_text("view")
    return name if name in ("wave", "lyrics") else "wave"
