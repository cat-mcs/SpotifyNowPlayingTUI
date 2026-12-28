"""What is playing, the controls, and starting a song from a list. dbus.py (Linux) and mac.py do the talking,
both in the terms of MPRIS (https://specifications.freedesktop.org/mpris-spec/latest/), with times in
millionths of a second. A player may take its time to answer, so it is only ever asked from the threads of
this module.
"""

import queue
import threading
import time

from .common import MAC, background, debug

if MAC:
    from . import mac as backend
else:
    from . import dbus as backend

LOOPS = ["None", "Playlist", "Track"]  # the order r goes through them


def is_spotify(name):  # the app itself: not spotifyd, or another client with spotify in its name
    return (name or "").split(".")[0] == "spotify"


def alone(uri):
    """Spotify on Linux can't start a song in Liked Songs (seen in 1.2.95): whatever the address, it loads the
    song's album, at times on another song. So it is asked for the song alone, and the queue sees to what
    comes after it. The whole list, opened without a song, does play."""
    return not MAC and bool(uri) and uri.endswith(":collection")


def props(name):
    got = backend.props(name)
    return got and {"Metadata": {}, **got, "read_at": time.monotonic()}


def pick():
    """The player to show and its properties: one that is playing, or else Spotify."""
    found = [(name, p) for name in backend.players() if (p := props(name))]
    rank = lambda f: 2 * (f[1].get("PlaybackStatus") == "Playing") + is_spotify(f[0])
    return max(found, key=rank, default=(None, None))


def playing_id(p):
    return str(p["Metadata"].get("mpris:trackid", "")).split("/")[-1]


def ended(p):  # Spotify sits at the end of a song that nothing followed: it has nothing loaded
    return 0 < (p["Metadata"].get("mpris:length") or 0) <= (p.get("Position") or 0)


class Clock:
    """Seconds into the song: runs on between two readings, and by itself while Spotify wrongly reports 0."""

    def __init__(self):
        self.track = None
        self.base = self.when = 0.0
        self.running = False

    def at(self, when):
        return self.base + (when - self.when if self.running else 0)

    def read(self, p, track):
        when = p["read_at"]
        if (track, when) != (self.track, self.when):
            pos = (p.get("Position") or 0) / 1e6
            if not pos and track == self.track:
                pos = self.at(when)
            self.track, self.base, self.when = track, pos, when
            self.running = p.get("PlaybackStatus") == "Playing"
        return self.at(time.monotonic())


class Player:
    HOLD = 4  # Spotify takes a second or two to report a value it was given

    def __init__(self, lib):
        self.lib = lib  # knows which songs can be played, and under which ids
        self.refused = lambda tid: None  # told when a song turns out not to be available
        self.cur = None, None  # what pick() last found
        self.poke = threading.Event()  # look again now, not in a second
        self.todo = queue.SimpleQueue()
        self.pending = {}  # property -> (the value it was given here, until when to believe that)
        self.song, self.song_at = None, 0.0
        self.looped = -99.0  # when 'repeat song' was last seen on
        self.request = None  # the latest one to start a song: older ones give up
        self.half = False  # its list is not loaded yet, see Request.open_in_list()
        self.shuffle = False  # as it should be once the song is on, see Request.hold_shuffle()

    def start(self):
        background(self.watch)
        background(self.work)
        background(backend.listen, self.poke.set)  # players announce changes. Without: a look every second

    def watch(self):
        while True:
            try:
                self.cur = pick()
                if self.cur[0]:
                    self.keep_repeat(*self.cur)
            except Exception:
                debug("following the player")
            self.poke.wait(1)
            self.poke.clear()
            time.sleep(0.02)  # changes come in bursts

    def keep_repeat(self, name, p):
        """Spotify drops 'repeat song' to 'repeat all' on a skip: put it back."""
        now, song = time.monotonic(), playing_id(p)
        if song != self.song:
            self.song, self.song_at = song, now
        looped, self.looped = self.looped, -99.0
        if is_spotify(name) and "LoopStatus" not in self.pending:  # else it was changed with r just now
            if p.get("LoopStatus") == "Track":
                self.looped = now
            elif now - looped < 4 and now - self.song_at < 2.5:  # the drop may come after the new song
                self.set(name, "LoopStatus", "Track")

    def snapshot(self):
        """The player to show. Values just set here count until it reports them itself."""
        name, p = self.cur
        if name:
            for prop, (value, until) in list(self.pending.items()):
                if time.monotonic() > until or p.get(prop) == value:
                    self.pending.pop(prop, None)
                else:
                    p = {**p, prop: value}
        return name, p

    def wanted(self, prop, default):  # the value it was given just now, if any
        value, until = self.pending.get(prop, (None, 0))
        return value if time.monotonic() < until else default

    # ---- controls: done one at a time, in the order the keys were pressed ----
    def work(self):
        while True:
            job = self.todo.get()
            try:
                job()
            except Exception:
                debug("a control")
            self.poke.set()

    def do(self, method, *args):
        name = self.cur[0]
        if name:
            self.todo.put(lambda: backend.do(name, method, *args))

    def put(self, prop, value):
        name = self.cur[0]
        if name:
            self.pending[prop] = value, time.monotonic() + self.HOLD  # shown at once
            self.todo.put(lambda: self.set(name, prop, value))

    def set(self, name, prop, value):
        self.pending[prop] = value, time.monotonic() + self.HOLD
        backend.put(name, prop, value)

    def adjust(self, k):  # the keys for seeking, volume, shuffle and repeat
        name, p = self.snapshot()
        if not name:
            return
        if k in ",.<>":
            self.do("Seek", 5_000_000 if k in ".>" else -5_000_000)
        elif k in "+=-":
            self.volume(p.get("Volume", 1.0) + (-0.05 if k == "-" else 0.05))
        elif k == "z":
            self.shuffle = not p.get("Shuffle")
            self.put("Shuffle", self.shuffle)
        else:
            modes = [m for m in LOOPS if m in p.get("LoopModes", LOOPS)]
            was = p.get("LoopStatus", "None")
            self.put("LoopStatus", modes[(modes.index(was) + 1) % len(modes)] if was in modes else "None")

    def volume(self, part):
        self.put("Volume", round(max(0.0, min(1.0, part)), 2))

    def seek(self, part):
        m = self.cur[1]["Metadata"] if self.cur[0] else {}
        if m.get("mpris:length"):
            self.do("SetPosition", m["mpris:trackid"], int(m["mpris:length"] * max(0, min(0.999, part))))

    def play(self, tid, uri, ids=(), following=False, here=True):
        """Start a song of a list, or with tid None the list. ids: its songs as far as they are known,
        following: it is the next song anyway, here: the list is what Spotify is playing from."""
        if self.cur[0]:
            self.request = Request(self, tid, uri, ids, following, here)
            background(self.request.run)


class Request:
    """One go at starting a song, for as long as no newer one is made."""

    def __init__(self, player, tid, uri, ids, following, here):
        self.player, self.lib, self.name = player, player.lib, player.cur[0]
        self.tid, self.uri, self.ids, self.following, self.here = tid, uri, ids, following, here

    def stale(self):
        return self.player.request is not self

    def props(self):
        return props(self.name) or {"Metadata": {}}

    def do(self, method, *args):
        backend.do(self.name, method, *args)

    def run(self):
        self.player.shuffle = shuffle = bool(self.player.wanted("Shuffle", self.props().get("Shuffle")))
        if not shuffle and not self.tid:  # the whole list, in order: from its first song
            self.tid = next((i for i in self.ids if not self.lib.gone(i)), None)
        self.following = self.following and not shuffle
        self.open()
        if is_spotify(self.name):
            self.hold_shuffle()

    def open(self):
        p = self.props()
        right = self.lib.same(self.tid) if self.tid else set()
        sound = self.here and not self.player.half and not ended(p)  # what plays has its list behind it
        if sound and playing_id(p) in right:  # it is on already: from the top
            self.do("SetPosition", p["Metadata"]["mpris:trackid"], 0)
            if p.get("PlaybackStatus") != "Playing":
                self.do("Play")
            self.player.poke.set()
            return
        plain = not p.get("Shuffle") and p.get("LoopStatus") != "Track"
        if self.following and sound and plain and not alone(self.uri):
            self.do("Next")  # no need to load the list again
            if self.started(p, 1.5) in right or self.stale():
                return
        if self.tid and self.uri and not alone(self.uri):
            # the song alone is the last resort: nothing would play after it
            if self.open_in_list(right) or self.stale() or self.send(self.uri, 3):
                return
        for _ in range(2):
            if self.stale() or self.send("spotify:track:" + self.tid if self.tid else self.uri, 1.5):
                return

    def send(self, uri, secs, again=True):  # -> the song that starts, or None
        before = self.props()
        if self.stale():
            return None
        self.do("OpenUri", uri)
        song = self.started(before, secs, again)
        if song:
            self.player.half = False
        return song

    def started(self, before, secs, again=True):
        """Wait for another song, or with again the same one from the top -> its id, or None."""
        end = time.monotonic() + secs
        song, at = playing_id(before), before.get("Position") or 0
        while time.monotonic() < end and not self.stale():
            time.sleep(0.1)
            p = self.props()
            now, pos = playing_id(p), p.get("Position") or 0
            if now and not ended(p) and (now != song or (again and pos < at - 1_000_000)):
                self.player.poke.set()
                return now
            at = max(at, pos)
        return None

    def open_in_list(self, right):  # -> True if a song of the list plays
        """Spotify on Linux (seen in 1.2.95) has three faults here, so where it lands is checked:
        - the first OpenUri for a song in a list fails and unloads what was loaded; the second, 0.7 s later or
          more, works. So they go in pairs: to stop after the first leaves nothing to play next.
        - it counts the unavailable songs, then leaves them out: the song after n of them starts n songs late.
          So an earlier one is asked for.
        - with shuffle on, the first place in the list means any song."""
        can = [i for i in self.ids if i in right or not self.lib.gone(i)]
        want = next((can.index(i) for i in (self.tid, *right) if i in can), None)
        ask = None if MAC else want  # the place to ask for
        landed = None
        for attempt in range(3):
            if self.stale():
                return False
            if attempt and not self.lib.playable(self.tid):  # may ask the web, so only when it did not start
                self.player.refused(self.tid)
                return landed is not None  # asking again only does harm
            if ask == 0 and self.props().get("Shuffle"):
                backend.put(self.name, "Shuffle", False)  # hold_shuffle() puts it back
                end = time.monotonic() + 2
                while self.props().get("Shuffle") and time.monotonic() < end:
                    time.sleep(0.1)
            uri = f"spotify:track:{self.tid if ask is None else self.ids[ask]}?context={self.uri}"
            self.player.half = True
            landed = self.send(uri, 0.8, False) or self.send(uri, 2.5)
            if not landed:
                continue
            for _ in range(6):  # sometimes another song of the list starts first
                if landed in right:
                    return True
                time.sleep(0.1)
                landed = playing_id(self.props()) or landed
            at = next((n for n, i in enumerate(can) if landed in self.lib.same(i)), None)
            if ask is None or at is None:
                return True  # leave it be: another song of the list
            ask = max(0, min(len(self.ids) - 1, ask + want - at))  # as far off as this one was
        return landed is not None

    def hold_shuffle(self):  # Spotify remembers shuffle per playlist, and flips it on loading one
        end, tries = time.monotonic() + 3, 0
        while time.monotonic() < end and not self.stale() and tries < 3:
            want = self.player.shuffle  # z may be pressed meanwhile
            if bool(self.props().get("Shuffle")) != want:
                tries += 1
                self.player.set(self.name, "Shuffle", want)
                self.player.poke.set()
                time.sleep(0.4)
            time.sleep(0.1)
