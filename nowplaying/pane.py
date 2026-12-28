"""The library pane: your playlists or saved albums on the left, and on the right the songs of one of those,
or of what is playing, or the queue, or the search. Where there is no room for two columns, the one in use.
"""

import contextlib
import json
import time

from .common import background, cell, fit, load_text, mmss, save_text, width
from .online import Web
from .player import alone
from .search import section, song
from .theme import B, R, theme
from .upnext import UpNext

ICON = {True: "󰐊", False: "󰏤"}  # playing, paused
TABS = "playlists", "albums"  # of the left column
LISTS = "playlist", "album"  # the rows there that have songs
SPLIT = 66  # columns needed to show both


def to(x):
    return f"\x1b[{x}G"  # cursor to this column: keeps columns straight whatever a title does


class Pane:
    """mode, of the right column: 'now' = what is playing, 'open' = the list picked on the left, 'queue',
    'search'."""

    def __init__(self, lib, play):
        self.lib, self.start_playing = lib, play
        self.queue = UpNext(lib, self.play)
        self.web = Web(lib)
        self.cur, self.title = None, ("", "")  # id of the current song, and its name and first artist
        self.focus = "main"  # or 'side', the left column
        self.typing = None  # or in which field: 'main' or 'side', a filter, or 'search'
        self.filter = self.sfilter = self.query = ""
        self.notice = "", 0.0  # a message for the last line, and until when
        self.dirty, self.drawn, self.body = True, None, []  # see draw()
        self.h = 1  # rows of the columns
        # right
        self.mode, self.opened = "now", None  # opened: address of the open list
        self.uri = None  # which of the lists behind the song to show, if a was pressed
        self.sel = self.top = 0  # the selected row, and the first one on screen
        self.touched = 0.0  # when it was last used
        self.places = {}  # (mode, opened) -> where its selection was
        self.found, self.made = [], None  # the search's rows, and what they were made for
        self.hunting = False
        self.trail = []  # online pages opened from the search: (page, title, where to come back to)
        # left
        self.tab = load_text("tab") if load_text("tab") in TABS else TABS[0]
        self.sides, self.sides_for = [], None  # its rows, and what they were made for
        self.ssel = self.stop = self.sw = 0  # the selected row, the first one on screen, the width
        self.closed = set()  # folders folded shut, by path
        with contextlib.suppress(ValueError, TypeError):
            self.closed.update(json.loads(load_text("closed.json")))

    # ---- playing ----
    def play(self, tid, uri, following=False):  # a song of a list, or with tid None the list
        ids = self.lib.songs(uri)
        if tid and self.lib.gone(tid):
            self.refused(tid)
            return
        if alone(uri):
            if not tid and not self.queue.shuffle:
                tid = next((i for i in ids if not self.lib.gone(i)), None)
            if tid:
                self.queue.follow(uri, ids, tid)
        here = uri is None or uri == self.lib.ctx
        self.lib.started(uri)
        self.start_playing(tid, uri, ids, following, here)

    def say(self, text):
        self.notice = text, time.monotonic() + 5

    def name(self, tid):
        return (self.lib.song(tid) or {}).get("name") or "This song"

    def refused(self, tid):  # Spotify would skip about, or reload the list on another song
        self.say(f"“{self.name(tid)}” is not available on Spotify in your country")

    def track(self, tid, name, artist):  # what is on now
        if tid != self.cur:
            self.cur, self.title, self.dirty = tid, (name, artist), True
            self.lib.set_track(tid)

    def is_on(self, s):  # Spotify may play another copy of the same song, under a different id
        name, artist = self.title
        same = s["name"] == name and s["artist"].startswith(artist)
        return same or (self.cur and self.lib.real(s["id"]) == self.lib.real(self.cur))

    # ---- right column ----
    def view(self):  # the list in it: dict(uri, kind, name, ids), or None
        if self.mode == "queue":
            return dict(uri=None, kind="playlist", name="queue", ids=[tid for tid, _ in self.queue.items])
        if self.mode == "open":
            ids, album = self.lib.songs(self.opened), self.lib.local.saved.get(self.opened)
            if not album:
                name = self.lib.local.lists.get(self.opened, ("",))[0]
                return dict(uri=self.opened, kind="playlist", name=name, ids=ids)
            if not ids or not all(map(self.lib.local.songs.get, ids)):
                self.lib.ask(self.opened)
            return dict(uri=self.opened, kind="album", name=album["name"], ids=ids, label=album["type"])
        views = self.lib.views
        return next((v for v in views if v["uri"] == self.uri), views[0] if views else None)

    def visible(self, v):  # places in the list of the songs that match the filter
        q = self.filter.casefold()
        if not q:
            return range(len(v["ids"]))
        songs = (self.lib.song(i) or song(i, "") for i in v["ids"])
        return [at for at, s in enumerate(songs) if q in f"{s['name']} {s['artist']}".casefold()]

    def playing_row(self, v):  # place of the current song in the list, if that is what plays
        if self.mode == "queue" or (self.mode == "open" and v["uri"] != self.lib.ctx):
            return None
        at = self.lib.where(self.cur, v["ids"])
        if at is None:
            songs = map(self.lib.song, v["ids"])
            at = next((n for n, s in enumerate(songs) if s and self.is_on(s)), None)
        return at

    def results(self):  # rows of the search: an online page, or what was found last
        if self.trail:
            return self.trail[-1][0]["rows"]
        if (self.query, self.lib.local.taken) != self.made and not self.hunting:
            self.hunting = True  # it can take up to a second: the screen keeps moving
            background(self.hunt)
        return self.found

    def hunt(self):  # until no newer query has been typed
        try:
            while (self.query, self.lib.local.taken) != self.made:
                self.made = self.query, self.lib.local.taken
                self.found = self.search(self.made[0].strip())
        finally:
            self.hunting = False
            self.lib.changed()

    def search(self, q):
        found, fixed = self.lib.local.search(q)
        rows = [dict(kind="online", name=f"Search all of Spotify for “{q}”")] if q else []
        if fixed:
            rows.append(dict(kind="head", name=f"showing “{fixed}”"))
        return rows + [row for label, part in found.items() for row in section(label, part)]

    def idle(self):  # it follows the current song
        away = time.monotonic() - self.touched > 15
        return self.mode == "now" and not self.typing and not self.filter and away

    def show(self, mode, opened=None):  # something else, in the place where that was left
        if (mode, opened) == (self.mode, self.opened):
            return
        self.places[self.mode, self.opened] = self.sel, self.top
        self.mode, self.opened, self.filter = mode, opened, ""
        at = self.places.get((mode, opened))
        if not at:
            n = (self.playing_row(self.view()) if mode == "open" else None) or 0
            at = n, n - self.h // 2
        self.sel, self.top = at
        self.touched = 0.0 if mode == "now" else time.monotonic()

    def show_now(self):
        self.show("now")
        self.point()
        self.filter, self.touched = "", 0.0

    def enter(self, title, kind, id_, **info):  # an online page
        self.trail.append((self.web.page(kind, id_, **info), title, self.sel, self.top))
        self.sel = self.top = 0

    def new_search(self):
        self.trail, self.typing = [], "search"
        self.sel = self.top = 0

    def chosen(self):
        """The selected song: (id, address of the list to play it from, its place there), or None."""
        if self.mode == "search":
            rows = self.results()
            e = rows[self.sel] if self.sel < len(rows) else {}
            if e.get("kind") != "song":
                return None
            self.lib.own.setdefault(e["id"], e)
            return e["id"], e["album"] and "spotify:album:" + e["album"], None
        v = self.view()
        rows = self.visible(v) if v else []
        if self.sel >= len(rows):
            return None
        at = rows[self.sel]
        return v["ids"][at], v["uri"], at

    def start(self, opening=False):  # play or open the selected row. opening: never play
        self.touched = time.monotonic()
        rows = self.results() if self.mode == "search" else []
        e = rows[self.sel] if self.sel < len(rows) else {}
        kind, got = e.get("kind"), not opening and self.chosen()
        if kind == "playlist":
            self.set_tab("playlists")
            self.show("open", e["uri"])
            self.point()
        elif kind == "online":
            q = self.query.strip()
            self.enter("all of Spotify  " + q, "find", q)
        elif kind == "artist":
            self.enter(e["name"], kind, e["id"], name=e["name"])
        elif kind == "album":
            self.enter(f"{e['name']}  {e['artist']}", kind, e["id"], name=e["name"], artist=e["artist"])
        elif got and self.mode == "queue":
            self.queue.take(got[0])
        elif got:
            tid, uri, at = got
            now = self.playing_row(self.view()) if self.mode != "search" else None
            self.play(tid, uri, now is not None and uri == self.lib.ctx and at == now + 1)
            if self.filter:
                self.filter, self.sel = "", at  # back to the whole list, on the song just picked

    def enqueue(self):  # the selected song: into the queue, or out of it again
        self.touched = time.monotonic()
        got = self.chosen()
        if not got:
            if self.mode == "search":
                self.say("only songs can be queued")
            return
        tid, uri, _ = got
        if self.lib.gone(tid) and not self.queue.place(tid):
            self.refused(tid)
        elif self.queue.toggle(tid, uri):
            self.say(f"queued “{self.name(tid)}”")
        else:
            self.say(f"took “{self.name(tid)}” out of the queue")

    # ---- left column ----
    def side(self):  # its rows
        key = self.sfilter, self.tab, self.lib.local.taken, len(self.queue.items), len(self.closed)
        if key != self.sides_for:
            same = self.sides_for and self.sides_for[:2] == key[:2]  # only the library has changed
            was = self.sides[self.ssel] if same and self.ssel < len(self.sides) else None
            self.sides, self.sides_for = self.side_rows(), key
            mark = lambda e: (e["kind"], e.get("path") or e.get("uri"))
            at = next((n for n, e in enumerate(self.sides) if was and mark(e) == mark(was)), None)
            if at is not None:
                self.ssel = at
            elif self.sfilter:
                self.ssel = self.stop = 0
            else:
                self.point()
            self.ssel = max(0, min(self.ssel, len(self.sides) - 1))
        return self.sides

    def side_rows(self):
        local, q = self.lib.local, self.sfilter.casefold()
        lists = list(local.saved.values()) if self.tab == "albums" else local.rows
        if q:
            text = lambda e: f"{e['name']} {e.get('artist', '')}".casefold()
            return [e for e in lists if e["kind"] in LISTS and q in text(e)]
        rows = [dict(kind="now", name="Playing now"), dict(kind="search", name="Search")]
        if self.queue.items:
            rows.insert(1, dict(kind="queue", name=f"Queue  {len(self.queue.items)}"))
        return rows + (lists if self.tab == "albums" else self.tree(lists))

    def tree(self, rows):  # without what is in closed folders
        out, path = [], []
        for row in rows:
            del path[row["depth"] :]
            inside = "/".join(path)
            hidden = any("/".join(path[:n]) in self.closed for n in range(1, len(path) + 1))
            row = dict(row, folder=inside)
            if row["kind"] == "folder":
                path.append(row["name"].replace("/", " "))
                row.update(path="/".join(path), closed="/".join(path) in self.closed, uris=[])
            else:
                for f in out:
                    if f["kind"] == "folder" and (inside + "/").startswith(f["path"] + "/"):
                        f["uris"].append(row["uri"])
            if not hidden:
                out.append(row)
        return out

    def picked(self):  # the selected row
        rows = self.side()
        return rows[self.ssel] if rows else {"kind": None}

    def select(self, path):  # a folder
        self.ssel = next((n for n, e in enumerate(self.side()) if e.get("path") == path), self.ssel)

    def fold(self, e, shut):
        (self.closed.add if shut else self.closed.discard)(e["path"])
        save_text("closed.json", json.dumps(sorted(self.closed)))

    def point(self):  # select what the right column shows, or the closed folder that has it
        for n, e in enumerate(self.side()):
            shut = e["kind"] == "folder" and e["closed"] and self.opened in e["uris"]
            if e["kind"] == self.mode or (self.mode == "open" and (shut or e.get("uri") == self.opened)):
                self.ssel = n
                return

    def apply(self):  # the other way round
        e = self.picked()
        if e["kind"] in LISTS:
            self.show("open", e["uri"])
        elif e["kind"] and e["kind"] != "folder":
            self.show(e["kind"])

    def in_tab(self, uri):  # is this list in the tab on show
        return (uri in self.lib.local.saved) == (self.tab == "albums")

    def set_tab(self, tab):
        if tab == self.tab:
            return
        self.tab, self.sfilter = tab, ""
        save_text("tab", tab)
        self.point()
        if self.mode == "open" and not self.in_tab(self.opened):  # open the first of this tab instead
            self.ssel = next((n for n, e in enumerate(self.side()) if e["kind"] in LISTS), 0)
            self.apply()

    def to_side(self):  # from 'Playing now', land on the list that is playing
        v, ctx = self.view(), self.lib.ctx
        if self.focus == "main" and self.mode == "now" and v and v["uri"] == ctx:
            if ctx in self.lib.local.lists and self.in_tab(ctx):
                self.show("open", ctx)
                self.point()
        self.focus = "side"

    # ---- keys and mouse ----
    def move(self, d, col=None):
        if (col or self.focus) == "side":
            self.ssel = max(0, min(len(self.side()) - 1, self.ssel + d))
            self.apply()
            return
        self.touched = time.monotonic()
        v = None if self.mode == "search" else self.view()
        rows = self.results() if self.mode == "search" else self.visible(v) if v else []
        at, way = max(0, min(len(rows) - 1, self.sel + d)), 1 if d > 0 else -1
        while self.mode == "search" and 0 <= at < len(rows) and rows[at]["kind"] == "head":
            at += way
        if 0 <= at < len(rows):
            self.sel = at
        elif way < 0:
            self.top = 0  # show the heading above the first row

    def clear_side(self):
        self.sfilter, self.sides_for = "", None
        self.side()

    def stop_typing(self):  # the pane went out of sight
        if self.typing == "side":
            self.clear_side()
        self.typing = None

    def type_key(self, k):
        field = self.typing
        if k in ("up", "down"):
            self.move(-1 if k == "up" else 1)
        elif k in ("pgup", "pgdn"):
            self.move(-self.h if k == "pgup" else self.h)
        elif k == "queue" and field != "side":
            self.enqueue()
        elif k in ("enter", "esc", "tab"):
            self.typing = None
            if field == "main" and k == "esc":
                self.filter, self.touched = "", 0.0
            elif field == "side":
                if k != "esc" and self.side():
                    self.apply()
                    self.focus = "main"
                self.clear_side()
            elif field == "search" and k == "enter":
                self.start()
        elif k == "backspace" or (len(k) == 1 and k.isprintable()):
            name = {"main": "filter", "side": "sfilter", "search": "query"}[field]
            typed = getattr(self, name)
            setattr(self, name, typed[:-1] if k == "backspace" else typed + k)
            if field == "side":
                self.apply()
            else:
                self.sel = self.top = 0
                self.touched = time.monotonic()
            if field == "search":
                self.trail = []

    def key(self, k):  # -> True if the key was ours
        self.dirty = True
        left, searching, far = self.focus == "side", self.mode == "search", 10**6
        steps = dict(up=-1, k=-1, down=1, j=1, pgup=-self.h, pgdn=self.h, home=-far, g=-far, end=far, G=far)
        if self.typing:
            self.type_key(k)
        elif k in steps:
            self.move(steps[k])
        elif k == "1":
            self.show_now()
            self.focus = "main"
        elif k in ("2", "4"):
            self.lib.local.refresh()
            self.set_tab("playlists" if k == "2" else "albums")
            self.to_side()
        elif k == "3":
            self.lib.local.refresh()
            self.show("search")
            self.point()
            self.focus = "main"
            if (searching and not left) or not self.trail:  # else back to the page that was being browsed
                self.query = ""
                self.new_search()
        elif k == "a":  # the next of the lists behind the current song
            views, v = self.lib.views, self.view()
            if self.mode == "now" and v in views:
                self.uri = views[(views.index(v) + 1) % len(views)]["uri"]
            self.show_now()
        elif k == "o":
            page = self.trail[-1][0] if self.trail and not left else {}
            v = page if searching else self.view()
            if v and v["uri"] and not (left and self.picked()["kind"] == "folder"):
                self.play(None, v["uri"])
        elif k == "/" and left:
            self.typing = "side"
        elif k == "/" and searching:
            self.typing = "search"
            if self.trail:
                self.new_search()
        elif k == "/":
            self.typing, self.filter, self.sel, self.touched = "main", "", 0, time.monotonic()
        else:
            return self.side_key(k) if left else self.main_key(k)
        return True

    def side_key(self, k):
        e = self.picked()
        folder, into = e["kind"] == "folder", k in ("l", "right", "enter")
        if k in ("h", "left"):  # shut the folder, or go up to the one this playlist is in
            if folder and not e["closed"]:
                self.fold(e, True)
            elif e.get("folder"):
                self.select(e["folder"])
        elif into and folder:
            if k == "enter" or e["closed"]:
                self.fold(e, not e["closed"])
        elif into or k == "tab":
            self.focus = "main"
            if into and self.mode == "search" and not self.query:
                self.typing = "search"
        elif k in ("queue", "e"):
            self.say("pick a song on the right to queue it")
        else:
            return k in ("esc", "backspace")
        return True

    def main_key(self, k):
        back = k in ("h", "left", "esc", "backspace")
        if k in ("esc", "backspace") and self.filter:
            self.filter, self.touched = "", 0.0
        elif back and self.mode == "search" and self.trail:
            *_, self.sel, self.top = self.trail.pop()
        elif back or k == "tab":
            self.to_side()
        elif k in ("l", "right"):
            if self.mode == "search":
                self.start(opening=True)
        elif k == "enter":
            self.start()
        elif k in ("queue", "e"):  # shift+enter, which many terminals send as a plain enter
            self.enqueue()
        else:
            return False
        return True

    def column(self, x):
        return self.focus if not self.sw else "side" if x <= self.sw + 1 else "main"

    def wheel(self, x, d):
        self.dirty = True
        self.move(d, self.column(x))

    def click(self, x, line):  # within the pane. A click selects, another one plays
        self.dirty = True
        col, line = self.column(x), line - 2
        if self.typing:
            self.type_key("tab") if self.typing == "side" else self.stop_typing()
        self.focus = col
        if self.focus == "side" and line == -2:  # the tabs: 'playlists  albums'
            self.set_tab(TABS[x > len(TABS[0])])
        elif not 0 <= line < self.h:
            return
        elif self.focus == "side":
            if self.stop + line < len(self.side()):
                self.ssel = self.stop + line
                self.apply()
                e = self.picked()
                if e["kind"] == "folder":
                    self.fold(e, not e["closed"])
        else:
            at, v = self.top + line, None if self.mode == "search" else self.view()
            rows = self.results() if self.mode == "search" else self.visible(v) if v else []
            if at >= len(rows) or (self.mode == "search" and rows[at]["kind"] == "head"):
                return
            if at == self.sel and time.monotonic() - self.touched < 5:
                self.start()
            else:
                self.sel, self.touched = at, time.monotonic()

    # ---- drawing: each column is a title and self.h rows, of w cells, that end before screen column x ----
    def draw(self, w, h, playing, x0=1):  # x0: screen column of the pane -> h lines of w cells
        self.h = max(1, h - 4)
        state = self.lib.version, playing, self.idle(), w, h, x0
        if self.dirty or state != self.drawn:
            self.dirty, self.drawn = False, state
            self.body = self.columns(w, x0, playing)
        return [*self.body, theme.dim + cell(self.hints(), w) + R][:h]

    def columns(self, w, x0, playing):
        if w < SPLIT:
            self.sw = 0
            title, *rows = (self.draw_side if self.focus == "side" else self.draw_main)(w, x0 + w, playing)
            rule = theme.dim + "─" * w + R
            return [title, rule, *rows, rule]
        self.sw = max(22, min(36, w * 3 // 10))
        left = self.draw_side(self.sw, x0 + self.sw, playing)
        right = self.draw_main(w - self.sw - 3, x0 + w, playing)
        between = f"{to(x0 + self.sw)}{theme.dim} │ {R}"
        title, *rows = (a + between + b for a, b in zip(left, right))
        rule = f"{theme.dim}{'─' * (self.sw + 1)}%s{'─' * (w - self.sw - 2)}{R}"
        return [title, rule % "┬", *rows, rule % "┴"]

    def filled(self, lines, w):
        return (lines + [" " * w] * self.h)[: self.h + 1]

    def scrolled(self, sel, top, n):  # keep the selection on screen
        sel = max(0, min(sel, n - 1))
        top = max(sel - self.h + 1, min(top, sel))
        return sel, max(0, min(top, n - self.h))

    def title_line(self, col, left, right, w):
        right = cell(right, min(width(right), max(0, w - 4)))
        colour = theme.accent + B if self.focus == col else theme.dim
        return f"{colour}{cell(left, w - width(right))}{R}{theme.dim}{right}{R}"

    def bar(self, col, selected):  # the background of a row
        return (theme.sel if self.focus == col else theme.sel2) if selected else ""

    def draw_side(self, w, x, playing):
        local, rows = self.lib.local, self.side()
        self.ssel, self.stop = self.scrolled(self.ssel, self.stop, len(rows))
        if self.typing == "side":
            out = [self.title_line("side", f"/{self.sfilter}▏", "", w)]
        else:  # the tab on show bright, the other dim
            on = theme.accent + B if self.focus == "side" else theme.text
            tabs = "  ".join((on if tab == self.tab else theme.dim) + tab + R for tab in TABS)
            out = [tabs + " " * (w - len("  ".join(TABS)))]
        for at, e in enumerate(rows[self.stop : self.stop + self.h], self.stop):
            out.append(self.side_row(e, self.bar("side", at == self.ssel), w, x, playing))
        if not rows:
            out.append(theme.dim + cell(f"  no {self.tab[:-1]} matches", w) + R)
        elif not (local.saved if self.tab == "albums" else local.rows):
            none = "no saved albums" if self.tab == "albums" else ""
            note = {"reading": "reading library…", "missing": "no library found"}.get(local.state, none)
            out.append(theme.dim + cell("  " + note, w) + R)
        return self.filled(out, w)

    def side_row(self, e, bar, w, x, playing):
        kind, lead, count, after = e["kind"], "  ", "", ""
        if kind in LISTS:
            on = e["uri"] == self.lib.ctx
            colour = theme.accent + B if on else theme.text
            lead = f"{theme.good}{ICON[playing]} " if on else lead
            count = len(e["ids"]) or ("" if kind == "album" else 0)
            after = e.get("artist", "")
        elif kind == "folder":  # green: the playlist that is on is in there
            on = e["closed"] and self.lib.ctx in e["uris"]
            colour = theme.good if on else theme.second
            lead = (theme.good if on else theme.dim) + ("▸ " if e["closed"] else "▾ ")
            count = len(e["uris"]) if e["closed"] else ""
        else:
            colour = theme.second
            lead = colour + {"now": "♪ ", "search": "/ ", "queue": "+ "}[kind]
        room = w - 2 - (5 if count != "" and w >= 24 else 0)
        name = fit(" " * e.get("depth", 0) + e["name"], room)
        room -= width(name)
        after = cell("  " + after, room) if room > 4 else " " * room
        end = f"{to(x - 5)}{count:>5}" if w >= 24 and count != "" else ""
        return f"{bar}{lead}{colour}{name}{R}{bar}{theme.dim}{after}{end}{R}"

    def draw_main(self, w, x, playing):
        over = self.mode == "queue" and not self.queue.items
        if over or (self.mode == "open" and self.opened not in self.lib.local.lists):
            self.show_now()  # the last one has started, or the list is no longer yours
        return self.filled((self.draw_search if self.mode == "search" else self.draw_list)(w, x, playing), w)

    def draw_list(self, w, x, playing):  # a playlist, an album, the queue…
        v = self.view()
        if not v:
            note = theme.dim + cell("Finding the track list…", w) + R
            return [self.title_line("main", "playing now", "", w), note]
        ids, rows, now = v["ids"], self.visible(v), self.playing_row(v)
        if now is not None and self.idle():
            self.sel, self.top = now, now - self.h // 2
        self.sel, self.top = self.scrolled(self.sel, self.top, len(rows))
        shown = rows[self.top : self.top + self.h]
        self.lib.need(ids if self.filter else [ids[at] for at in shown])  # filtering needs every title
        if self.filter or self.typing == "main":
            name, count = "/" + self.filter + "▏" * (self.typing == "main"), f"  {len(rows)} found"
        else:
            name = v["name"] if v["kind"] == "playlist" else f"{v.get('label', v['kind'])}  {v['name']}"
            count = "  top tracks" if v["kind"] == "artist" else f"  {len(ids)} tracks"
        out = [self.title_line("main", name, count, w)]
        if not ids and v["kind"] == "album":
            tried = v["uri"] in self.lib.failed or v["uri"] in self.lib.pages
            note = "couldn't load it from open.spotify.com" if tried else "Loading…"
            out.append(theme.dim + cell(note, w) + R)
        digits, artists = len(str(len(ids))), v["kind"] != "album" or v.get("label") == "compilation"
        for n, at in enumerate(shown, self.top):
            lead = cell(ICON[playing], digits) if at == now else str(at + 1).rjust(digits)
            s = self.lib.song(ids[at]) or song(ids[at], "…")
            out.append(self.song_row(s, lead, at == now, self.bar("main", n == self.sel), w, x, artists))
        return out

    def draw_search(self, w, x, playing):  # results from the library, or an online page
        rows = self.results()
        page, title = self.trail[-1][:2] if self.trail else ({}, "")
        headed = bool(rows) and rows[0]["kind"] == "head"
        self.sel, self.top = self.scrolled(self.sel or int(headed), self.top, len(rows))
        if self.sel == 1 and self.h > 1 and headed:
            self.top = 0
        n = sum(e["kind"] not in ("online", "head") for e in rows)
        if page:
            out = [self.title_line("main", "‹ " + title, f"  {n}" if n else "", w)]
        else:
            name = "search  " + self.query + "▏" * (self.typing == "search")
            out = [self.title_line("main", name, f"  {n} found" if rows else "", w)]
        if not rows:
            note = page["note"] if page else "type a song, artist, album or playlist"
            return [*out, theme.dim + cell(note, w) + R]
        for at, e in enumerate(rows[self.top : self.top + self.h], self.top):
            out.append(self.result_row(e, at, page, self.bar("main", at == self.sel), w, x, playing))
        return out

    def result_row(self, e, at, page, bar, w, x, playing):
        kind = e["kind"]
        if kind == "head":
            return theme.dim + cell(e["name"], w) + R
        if kind == "song":
            on = self.is_on(e)
            lead = ICON[playing] if on else " "
            if page.get("artist") is not None:  # an album: numbered
                lead = lead + " " if on else str(at + 1).rjust(2)
            return self.song_row(e, lead, on, bar, w, x)
        if kind == "playlist":
            return f"{bar}{theme.second}{cell('≡  ' + e['name'], w - 12)}{theme.dim}    playlist{R}"
        if kind == "artist":
            info = f"{to(x - 13)}{e.get('info', ''):>13}"
            return f"{bar}{theme.text}{cell('   ' + e['name'], w - 13)}{theme.dim}{info}{R}"
        if kind == "album":
            artist = "" if page.get("name") is not None else e["artist"]  # they are all by this one
            aw = (w - 13) * 2 // 5 if artist and w >= 44 else 0
            name = theme.text + cell("   " + e["name"], w - 7 - aw)
            artist = f"{theme.second}{to(x - 7 - aw)}{cell(artist, aw)}"
            return f"{bar}{name}{artist}{theme.dim}{to(x - 7)}{e.get('year', ''):>7}{R}"
        return f"{bar}{theme.second}{cell('↗  ' + e['name'], w)}{R}"  # the offer to search online

    def song_row(self, s, lead, on, bar, w, x, artists=True):
        gone, place = self.lib.gone(s["id"]), 0 if self.mode == "queue" else self.queue.place(s["id"])
        aw = (w - 13) * 2 // 5 if artists and w >= 44 else 0
        name = cell(s["name"], w - width(lead) - 9 - (aw + 2 if aw else 0))
        artist = f"{to(x - 9 - aw)}  {cell(s['artist'], aw)}" if aw else ""
        end = "n/a" if gone else f"next {place}" if place else mmss(s["ms"] / 1000) if s["ms"] else ""
        lead_, name_, artist_, end_ = theme.dim, theme.text, theme.second, theme.dim
        if on:
            lead_, name_ = theme.good, theme.accent + B
        elif gone:
            lead_ = name_ = artist_ = end_ = theme.off
        if place:
            end_ = theme.good
        return f"{bar}{lead_}{lead}  {name_}{name}{R}{bar}{artist_}{artist}{end_}{to(x - 7)}{end:>7}{R}"

    def hints(self):
        text, until = self.notice
        if time.monotonic() < until:
            return text
        if self.typing:
            enter = {"search": "go", "side": "open", "main": "done"}[self.typing]
            return f"↑↓ pick   ⏎ {enter}   esc cancel"
        if self.focus == "side" and self.picked()["kind"] == "folder":
            return "⏎ open or close   h close   / filter   3 search   1 playing now"
        if self.focus == "side":
            other = "4 albums" if self.tab == "playlists" else "2 playlists"
            return f"l open   o play it   / filter   {other}   3 search   1 playing now"
        if self.mode == "search" and self.trail:
            album = "   o play album" if self.trail[-1][0]["uri"] else ""
            return f"h back   l open   ⏎ play   e queue{album}   / new search"
        if self.mode == "queue":
            return "h library   ⏎ play now   e take out"
        find = "/ edit" if self.mode == "search" else "/ find   3 search"
        more = "" if self.mode == "now" else "   1 playing now"
        if self.mode == "now" and len(self.lib.views) > 1:
            more = "   a album/artist"
        return f"h library   ⏎ play   e queue   {find}{more}"
