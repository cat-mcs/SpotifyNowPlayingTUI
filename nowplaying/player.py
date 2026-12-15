"""The music player, over D-Bus (MPRIS): what is playing, the controls, and starting a song from a list.
Nothing here blocks the drawing loop: every call to the player is made from a thread of this module.
"""

import queue
import threading
import time

from gi.repository import Gio, GLib

from .common import debug

OBJ, IFACE = "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player"
PROPS, PREFIX = "org.freedesktop.DBus.Properties", "org.mpris.MediaPlayer2."


def call(svc, iface, method, sig=None, *args, path=OBJ):  # the answer as a tuple, or None if it failed
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        return bus.call_sync(
            svc, path, iface, method, GLib.Variant(sig, args) if sig else None, None, 0, 2000, None
        ).unpack()
    except GLib.Error:
        return None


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

    def start(self):
        for job in (self.watch, self.listen, self.work):
            threading.Thread(target=job, daemon=True).start()

    # ---- following the player ----
    def listen(self):  # the player announces changes: look at once instead of within a second
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        except GLib.Error:
            return  # the once-a-second look still works

        def changed(*_):
            self.poke.set()

        bus.signal_subscribe(None, None, None, OBJ, None, 0, changed)
        bus.signal_subscribe(
            "org.freedesktop.DBus",
            None,
            "NameOwnerChanged",
            None,
            "org.mpris.MediaPlayer2",
            Gio.DBusSignalFlags.MATCH_ARG0_NAMESPACE,
            changed,
        )
        GLib.MainLoop.new(ctx, False).run()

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
        call(svc, PROPS, "Set", "(ssv)", IFACE, name, GLib.Variant(sig, v))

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
            self.put(
                "LoopStatus",
                "s",
                {"None": "Playlist", "Playlist": "Track"}.get(now("LoopStatus", "None"), "None"),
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
        self, tid, context, following, first=None
    ):  # tid None = the whole context; following = it's the next track
        svc = self.cur[0]
        if not svc:
            return
        self.request += 1
        me = self.request

        def run():
            want = bool(self.wanted("Shuffle", (props(svc) or {}).get("Shuffle")))
            # the whole list, in order: start at its first song
            self.open(
                svc, me, first if not tid and first and not want else tid, context, following and not want
            )
            if is_spotify(svc):
                self.hold_shuffle(svc, me, want)

        threading.Thread(target=run, daemon=True).start()

    def open(self, svc, me, tid, context, following):
        # Spotify ignores the first OpenUri for a track in a context and obeys the second,
        # if it comes 0.7 s later or more.
        right = self.same(tid) if tid else set()

        def current():
            return playing_id(props(svc))

        def changed(before, secs):  # wait for another song -> its id, or None
            end = time.monotonic() + secs
            while time.monotonic() < end and me == self.request:
                time.sleep(0.1)
                now = current()
                if now and now != before:
                    self.poke.set()
                    return now
            return None

        p = props(svc) or {}
        before = playing_id(p)
        if tid and before in right:  # already on: from the top
            call(svc, IFACE, "SetPosition", "(ox)", p["Metadata"]["mpris:trackid"], 0)
            if p.get("PlaybackStatus") != "Playing":
                call(svc, IFACE, "Play")
            self.poke.set()
            return
        if following and not p.get("Shuffle") and p.get("LoopStatus") != "Track":
            call(svc, IFACE, "Next")  # no need to load the playlist again
            if changed(before, 1.5) in right or me != self.request:
                return
            before = current()
        uri = "spotify:track:" + tid if tid else context
        sends = [uri + "?context=" + context] * 3 + [uri] if tid and context else [uri] * 2
        missed = 0  # times another song started instead
        for n, u in enumerate(sends):
            if me != self.request:
                return  # a newer pick took over
            if tid and (missed or n > 1) and not self.playable(tid):
                self.refused(tid)
                return  # sending it again only does harm
            call(svc, IFACE, "OpenUri", "(s)", u)
            now = changed(before, 0.7 if n == 0 and tid and context else 1.1)
            if now is None:
                if missed:
                    return  # the same other song again: this one can't be had
                continue
            if not tid:
                return
            for _ in range(6):  # sometimes another song of the list starts first
                if current() in right:
                    return
                time.sleep(0.1)
            missed += 1
            if missed == 2:
                return  # leave it be
            before = current()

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
