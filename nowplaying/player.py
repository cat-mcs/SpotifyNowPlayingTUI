"""The music player, in MPRIS terms: what is playing, the controls, and starting a song from a list.
On Linux that goes over D-Bus (dbus.py), on macOS over Apple events (mac.py); both answer the same questions.
Nothing here blocks the drawing loop: every call to the player is made from a thread of this module.
"""

import queue
import threading
import time

from .common import MAC, debug

if MAC:
    from . import mac as backend
else:
    from . import dbus as backend

OBJ, IFACE = "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player"
PROPS, PREFIX = "org.freedesktop.DBus.Properties", "org.mpris.MediaPlayer2."
LOOPS = ["None", "Playlist", "Track"]  # the order r goes through them


def alone(context):
    """Spotify on Linux can't start a song in Liked Songs (seen in 1.2.95): whatever the address, it loads the song's
    album, at times on another song. So it is asked for the song alone, and the queue sees to what comes after it.
    The whole list, opened without a song, does play."""
    return not MAC and bool(context) and context.endswith(":collection")


class Value:  # a D-Bus variant: its type and value
    def __init__(self, sig, v):
        self.sig, self.v = sig, v

    def unpack(self):
        return self.v


def call(svc, iface, method, sig=None, *args, path=OBJ):  # the answer as a tuple, or None if it failed
    return backend.call(svc, iface, method, sig, *args, path=path)


def problem():  # why no player can be reached, for the screen; None if nothing is wrong
    return backend.problem()


def is_spotify(svc):  # the Spotify app itself: not spotifyd and other clients that also have it in their name
    return (svc or "").split(".")[3:4] == ["spotify"]


def props(svc):
    out = call(svc, PROPS, "GetAll", "(s)", IFACE)
    return {"Metadata": {}, **out[0], "read_at": time.monotonic()} if out else None


def pick():  # the player to show: one that's playing, then Spotify
    out = call("org.freedesktop.DBus", "org.freedesktop.DBus", "ListNames", path="/org/freedesktop/DBus")
    best = None
    for svc in (n for n in (out[0] if out else ()) if n.startswith(PREFIX)):
        p = props(svc)
        if not p:
            continue
        score = (p.get("PlaybackStatus") == "Playing") * 2 + is_spotify(svc)
        if best is None or score > best[0]:
            best = score, svc, p
    return best[1:] if best else (None, None)


def playing_id(p):
    return str((p or {}).get("Metadata", {}).get("mpris:trackid", "")).split("/")[-1]


class Clock:
    """Seconds into the song: runs on smoothly between readings, and by itself when Spotify wrongly reports 0."""

    def __init__(self):
        self.track = None
        self.base = self.when = 0.0
        self.running = False

    def now(self):
        return self.base + (time.monotonic() - self.when if self.running else 0)

    def read(self, p, track):
        at = p["read_at"]
        if (track, at) != (self.track, self.when):
            pos = (p.get("Position") or 0) / 1e6
            if not pos and track == self.track:
                pos = self.base + (at - self.when if self.running else 0)
            self.track, self.base, self.when = track, pos, at
            self.running = p.get("PlaybackStatus") == "Playing"
        return self.now()


class Player:
    HOLD = 4  # Spotify takes a second or two to report a value it was given

    def __init__(self):
        self.cur = (None, None)  # (service, properties)
        self.poke = threading.Event()
        self.pending = {}
        self.todo = queue.SimpleQueue()
        self.loop_song = None
        self.loop_at = self.song_at = 0.0
        self.song = None
        self.request = 0  # number of the latest play(); older ones stop when it changes
        self.same = lambda tid: {tid}  # the ids Spotify may report for a song
        self.playable = lambda tid: True  # may take a moment; only asked when a song does not start
        self.refused = lambda tid: None  # told when a song turns out to be unavailable
        self.songs = lambda context: []  # the ids of a list's songs, in order, if known
        self.gone = lambda tid: False  # known to be unavailable
        self.half = False  # the last request was the first of a pair: Spotify has no list loaded

    def start(self):
        for job in (self.watch, self.listen, self.work):
            threading.Thread(target=job, daemon=True).start()

    # ---- following the player ----
    def listen(self):  # the player announces changes: look at once instead of within a second
        try:
            backend.listen(self.poke.set)
        except Exception:
            debug("listening to the player")  # the once-a-second look still works

    def watch(self):
        while True:
            try:
                cur = self.cur = pick()
                if cur[0]:
                    self.keep_repeat(*cur)
            except Exception:
                debug("following the player")  # never let this stop the updates
            self.poke.wait(1)
            self.poke.clear()
            time.sleep(0.02)  # changes come in bursts

    def snapshot(self):  # what to show: values just set here win until the player agrees
        svc, p = self.cur
        if svc:
            for name, (v, until) in list(self.pending.items()):
                if time.monotonic() > until or p.get(name) == v:
                    self.pending.pop(name, None)
                else:
                    p = {**p, name: v}
        return svc, p

    def wanted(self, name, default):
        v, until = self.pending.get(name, (None, 0))
        return v if time.monotonic() < until else default

    def keep_repeat(self, svc, p):  # Spotify drops 'repeat song' to 'repeat all' on a skip: put it back
        song = playing_id(p)
        now = time.monotonic()
        loop = p.get("LoopStatus")
        if song != self.song:
            self.song, self.song_at = song, now
        if not is_spotify(svc) or "LoopStatus" in self.pending:
            self.loop_song = None
            return  # just changed with r
        if loop == "Track":
            self.loop_song, self.loop_at = song, now
        elif (
            self.loop_song and now - self.loop_at < 4 and now - self.song_at < 2.5
        ):  # the drop can come after the new song
            self.loop_song = None
            self.set(svc, "LoopStatus", "s", "Track")
        else:
            self.loop_song = None  # switched off in Spotify itself

    # ---- controls ----
    def work(self):  # one at a time, in the order the keys were pressed
        while True:
            job = self.todo.get()
            try:
                job()
            except Exception:
                debug("a control")
            self.poke.set()

    def set(self, svc, name, sig, v):
        self.pending[name] = v, time.monotonic() + self.HOLD
        call(svc, PROPS, "Set", "(ssv)", IFACE, name, Value(sig, v))

    def control(self, method):  # PlayPause, Next, Previous
        svc = self.cur[0]
        if svc:
            self.todo.put(lambda: call(svc, IFACE, method))

    def put(self, name, sig, v):
        svc = self.cur[0]
        if not svc:
            return
        self.pending[name] = v, time.monotonic() + self.HOLD
        self.todo.put(lambda: self.set(svc, name, sig, v))

    def adjust(self, k):  # the keys for seek, volume, shuffle, repeat
        svc, p = self.cur
        if not svc:
            return

        def now(name, default):
            return self.wanted(name, p.get(name, default))

        if k in ",.<>":
            self.todo.put(lambda: call(svc, IFACE, "Seek", "(x)", 5_000_000 if k in ".>" else -5_000_000))
        elif k in "+=-":
            self.volume(now("Volume", 1.0) + (-0.05 if k == "-" else 0.05))
        elif k == "z":
            self.put("Shuffle", "b", not now("Shuffle", False))
        else:
            modes = [m for m in LOOPS if m in (p.get("LoopModes") or LOOPS)]
            was = now("LoopStatus", "None")
            self.put(
                "LoopStatus", "s", modes[(modes.index(was) + 1) % len(modes)] if was in modes else "None"
            )

    def volume(self, v):
        self.put("Volume", "d", round(max(0.0, min(1.0, v)), 2))

    def seek(self, part):  # to this fraction of the song
        svc, p = self.cur
        m = p["Metadata"] if svc else {}
        n = m.get("mpris:length")
        if n:
            self.todo.put(
                lambda: call(
                    svc, IFACE, "SetPosition", "(ox)", m["mpris:trackid"], int(n * max(0, min(0.999, part)))
                )
            )

    # ---- starting a song ----
    def play(
        self, tid, context, following, first=None, here=True
    ):  # tid None = the whole context; following = it's the next track; here = Spotify plays from this context
        svc = self.cur[0]
        if not svc:
            return
        self.request += 1
        me = self.request

        def run():
            want = bool(self.wanted("Shuffle", (props(svc) or {}).get("Shuffle")))
            # the whole list, in order: start at its first song
            song = first if not tid and first and not want else tid
            self.open(svc, me, song, context, following and not want, here)
            if is_spotify(svc):
                self.hold_shuffle(svc, me, want)

        threading.Thread(target=run, daemon=True).start()

    def ended(self, p):  # Spotify sits at the end of a song that nothing followed: it has nothing loaded
        n = p.get("Metadata", {}).get("mpris:length") or 0
        return n > 0 and (p.get("Position") or 0) >= n

    def started(self, svc, me, old, secs, again=True):
        # wait for another song, or (again) the same one from the top -> its id, or None
        end = time.monotonic() + secs
        song, at = playing_id(old), old.get("Position") or 0
        while time.monotonic() < end and me == self.request:
            time.sleep(0.1)
            p = props(svc) or {}
            now, pos = playing_id(p), p.get("Position") or 0
            if now and not self.ended(p) and (now != song or (again and pos < at - 1_000_000)):
                self.poke.set()
                return now
            at = max(at, pos)
        return None

    def open(self, svc, me, tid, context, following, here=True):
        right = self.same(tid) if tid else set()
        p = props(svc) or {}
        sound = here and not self.half and not self.ended(p)  # what plays has its list behind it
        if tid and sound and playing_id(p) in right:  # already on: from the top
            call(svc, IFACE, "SetPosition", "(ox)", p["Metadata"]["mpris:trackid"], 0)
            if p.get("PlaybackStatus") != "Playing":
                call(svc, IFACE, "Play")
            self.poke.set()
            return
        if (
            following
            and sound
            and not alone(context)
            and not p.get("Shuffle")
            and p.get("LoopStatus") != "Track"
        ):
            call(svc, IFACE, "Next")  # no need to load the playlist again
            if self.started(svc, me, p, 1.5) in right or me != self.request:
                return

        def send(uri, secs, again=True):  # -> the song that starts, or None
            old = props(svc) or {}
            if me != self.request:
                return None  # a newer pick took over
            call(svc, IFACE, "OpenUri", "(s)", uri)
            return self.started(svc, me, old, secs, again)

        if tid and context and not alone(context):
            if self.open_in_list(svc, me, tid, context, right, send) or me != self.request:
                return
            # the song alone is the last resort: nothing would play after it
            if send(context, 3) or me != self.request:
                self.half = False
                return
        uri = "spotify:track:" + tid if tid else context
        for _ in range(2):
            if send(uri, 1.5) or me != self.request:
                self.half = False
                return

    def open_in_list(self, svc, me, tid, context, right, send):  # -> True if a song of the list plays
        """Spotify on Linux (seen in 1.2.95) has three faults here, so where it lands is checked:
        - the first OpenUri for a song in a list fails and unloads what was loaded; the second, 0.7 s later or
          more, works. So they go in pairs: to stop after the first leaves nothing to play next.
        - it counts the unavailable songs, then leaves them out: the song after n of them starts n songs late.
          So an earlier one is asked for.
        - with shuffle on, the first place in the list means any song."""
        ids = self.songs(context)
        can = [i for i in ids if i in right or not self.gone(i)]
        want = next((n for n, i in enumerate(can) if i == tid), None)
        if want is None:
            want = next((n for n, i in enumerate(can) if i in right), None)
        ask = None if want is None or MAC else want  # the place to ask for
        landed = None
        for tries in range(3):
            if me != self.request:
                return False
            if tries and not self.playable(tid):
                self.refused(tid)
                return landed is not None  # asking again only does harm
            if ask == 0 and (props(svc) or {}).get("Shuffle"):
                call(svc, PROPS, "Set", "(ssv)", IFACE, "Shuffle", Value("b", False))  # play() puts it back
                end = time.monotonic() + 2
                while (props(svc) or {}).get("Shuffle") and time.monotonic() < end:
                    time.sleep(0.1)
            uri = "spotify:track:%s?context=%s" % (tid if ask is None else ids[ask], context)
            self.half = True
            landed = send(uri, 0.8, False) or send(uri, 2.5)
            if me != self.request:
                return False
            if landed is None:
                continue
            self.half = False
            for _ in range(6):  # sometimes another song of the list starts first
                if landed in right:
                    return True
                time.sleep(0.1)
                landed = playing_id(props(svc)) or landed
            at = next((n for n, i in enumerate(can) if landed in self.same(i)), None)
            if ask is None or at is None:
                return True  # leave it be: another song of the list
            ask = max(0, min(len(ids) - 1, ask + want - at))  # as far off as this one was
        return landed is not None

    def hold_shuffle(
        self, svc, me, want
    ):  # Spotify remembers shuffle per playlist and flips it on loading one
        end = time.monotonic() + 3
        sets = 0
        while time.monotonic() < end and me == self.request and sets < 3:
            if self.wanted("Shuffle", want) != want:
                return  # z was pressed meanwhile
            if bool((props(svc) or {}).get("Shuffle")) != want:
                sets += 1
                self.set(svc, "Shuffle", "b", want)
                self.poke.set()
                time.sleep(0.4)
            time.sleep(0.1)
