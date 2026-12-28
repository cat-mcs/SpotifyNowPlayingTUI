"""The spectrum's styles. Each draws 2 * half lines of chars columns from the bars cava sent last: two bars to
a column in stereo, a bar to every other column in the rest."""

import functools

from .theme import R, fg, mix, theme

TRAIL = 6  # how many older paths lattice-trail shows


def braille(left, right, way):  # a cell with so many dots lit in each column, from the top or (-1) the bottom
    dots = (0x01, 0x02, 0x04, 0x40)[::way][:left] + (0x08, 0x10, 0x20, 0x80)[::way][:right]
    return chr(0x2800 + sum(dots)) if dots else " "


FILL = {way: [braille(l, r, way) for l in range(5) for r in range(5)] for way in (1, -1)}


@functools.lru_cache(maxsize=4)
def shades(n, gradient, off):
    ramp = []
    for i in range(n):
        at = i / max(1, n - 1) * (len(gradient) - 1)
        low = min(int(at), len(gradient) - 2)
        ramp.append(mix(gradient[low], gradient[low + 1], at - low))
    return [[fg(mix(c, off, age / (TRAIL + 1))) for c in ramp] for age in range(TRAIL + 1)]


def ramp(n, age=0):
    """The theme's gradient in n steps, low to high, paler with age."""
    return shades(n, theme.now["grad"], theme.now["off"])[age]


def stereo(top, bottom, half, chars, trail):
    """The left channel above the centre line and the right one below it."""

    def side(bars, way):  # from the centre outwards
        fill = FILL[way]
        for row, colour in enumerate(ramp(half)):
            low = 4 * row
            lit = [0 if v <= low else 4 if v >= low + 4 else v - low for v in bars]
            yield colour + "".join([fill[5 * l + r] for l, r in zip(lit[::2], lit[1::2])]) + R

    return [*side(top, -1)][::-1] + [*side(bottom, 1)]


def dots(half, chars):
    """An empty grid, as (character, colour), the lowest row first."""
    row = [("·", theme.off), (" ", None)] * (chars // 2 + 1)
    return [row[:chars] for _ in range(2 * half)]


def paint(grid):
    lines = []
    for row in reversed(grid):
        line, last = [], None
        for char, colour in row:
            if colour != last and colour:
                line.append(colour)
                last = colour
            line.append(char)
        lines.append("".join(line) + R)
    return lines


def led(top, bottom, half, chars, trail):
    """A meter of the same pills as the time bar."""
    grid = dots(half, chars)
    for level, (row, colour) in enumerate(zip(grid, ramp(2 * half))):
        lit = "■", colour
        row[::2] = [lit if bar > level else row[0] for bar in top]
    return paint(grid)


def draw_path(grid, bars, colours):
    """The way through the grid from the top of one bar to the next."""
    last = bars[0]
    for x, bar in zip(range(0, len(colours), 2), bars):
        for level in range(min(last, bar), max(last, bar) + 1):
            grid[level - 1][x] = "●", colours[x]
        if x + 2 < len(colours):
            grid[bar - 1][x + 1] = "─", colours[x + 1]
        last = bar


def lattice_fill(top, bottom, half, chars, trail):
    """A path over a grid of dots, those below it lit by height."""
    grid = dots(half, chars)
    for level, (row, colour) in enumerate(zip(grid, ramp(2 * half)), 1):
        lit = "•", colour
        row[::2] = [lit if bar > level else row[0] for bar in top]
    draw_path(grid, top, ramp(chars))
    return paint(grid)


def lattice_trail(top, bottom, half, chars, trail):
    """A path with the last few fading behind it."""
    grid = dots(half, chars)
    for age, bars in reversed([*enumerate([top, *trail])]):  # the newest goes over the others
        draw_path(grid, bars, ramp(chars, age))
    return paint(grid)


DESIGNS = {"stereo": stereo, "led": led, "lattice-fill": lattice_fill, "lattice-trail": lattice_trail}
