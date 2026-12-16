"""The queue. Spotify's local controls have no "add to queue", so nowplaying keeps its own: just before a song ends it
starts the next one in the queue, and after the last one it goes back to the playlist, where that was left.
It only works while nowplaying is open, and Spotify's own queue screen does not show it.
"""

import random
import time


class UpNext:
    LEAD = 1.4  # seconds before the end: how long Spotify takes to obey (see Player.open)

    def __init__(self, play, lib):
        self.play, self.lib = play, lib  # play(track id, context uri, False)
        self.items = []
        self.version = 0  # items: dict(tid, uri, name)
        self.mine = set()  # ids of the queued song that is on
        self.resume = None  # (context, ids, song) to go back to
        self.moved = -99.0  # when we last changed the song
        self.song = None
        self.left = 1e9
        self.done = None  # the song already dealt with
        self.shuffle = self.wrap = False

    def place(self, tid):
        return next(
            (n for n, e in enumerate(self.items, 1) if e["tid"] == tid), 0
        )  # 1 = next, 0 = not queued

    def toggle(self, tid, uri, name):  # add, or take out again -> True if added
        at = self.place(tid)
        self.version += 1
        if at:
            del self.items[at - 1]
            return False
        self.items.append(dict(tid=tid, uri=uri, name=name))
        return True

    def take(self, tid):  # play this one now
        at = self.place(tid)
        if at:
            self.items.insert(0, self.items.pop(at - 1))
            self.advance(self.song)

    def moving(self):
        return time.monotonic() - self.moved < 5  # Spotify may not have got there yet

    def waiting(self, song):
        return bool(self.items or (self.resume and (song in self.mine or self.moving())))

    def tick(self, song, left, shuffle, loop, playing):  # several times a second; left = seconds to the end
        moving = self.moving()
        self.shuffle, self.wrap = shuffle, loop == "Playlist"
        if song != self.song:
            last, self.song = self.song, song
            if not moving and last and self.left < 15 and self.done != last and self.waiting(last):
                self.advance(last)
                return  # it ended early (crossfade): start the queue after all
        self.left = left
        if left > 15:
            self.done = None
        if playing and left <= self.LEAD and self.done != song and not moving and self.waiting(song):
            self.advance(song)

    def skip(self):  # the 'next' key -> True if the queue took it
        if not self.waiting(self.song):
            return False
        self.advance(self.song)
        return True

    def advance(self, song):  # song = the one that ends now
        if song not in self.mine and not (self.resume and self.moving()):
            ctx = self.lib.ctx
            ids = self.lib.local.lists.get(ctx, ("", ()))[1] or next(
                (v["ids"] for v in self.lib.views if v["uri"] == ctx), ()
            )
            self.resume = (ctx, ids, song) if ids else None
        self.done = song
        self.moved = time.monotonic()
        self.version += 1
        if self.items:
            e = self.items.pop(0)
            self.mine = self.lib.same(e["tid"])
            self.play(e["tid"], e["uri"], False)
            return
        back, self.resume, self.mine = self.resume, None, set()
        tid = back and self.after(*back)
        if tid:
            self.play(tid, back[0], False)

    def follow(
        self, ctx, ids, song
    ):  # Spotify will play nothing after this song: go on with its list from here
        self.resume, self.mine = (ctx, ids, song), self.lib.same(song)

    def after(self, ctx, ids, song):  # the song to go back to
        ok = lambda i: not self.lib.gone(i)
        if self.shuffle:
            rest = [i for i in ids if ok(i) and self.lib.real(i) != self.lib.real(song)]
            return random.choice(rest) if rest else None
        at = self.lib.where(song, ids)
        at = -1 if at is None else at
        return next((i for i in [*ids[at + 1 :], *(ids if self.wrap else ())] if ok(i)), None)
