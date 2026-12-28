"""The queue. Spotify's local controls have no "add to queue", so nowplaying keeps its own: just before a song
ends it starts the next one in the queue, and after the last one it goes back to the playlist, where that was
left. It only works while nowplaying is open, and Spotify's own queue screen does not show it.
"""

import random
import time


class UpNext:
    LEAD = 1.4  # seconds before the end: how long Spotify takes to obey (see Request.open_in_list)

    def __init__(self, lib, play):
        self.lib, self.play = lib, play  # play(id of a song, address of the list to play it from)
        self.items = []  # such pairs
        self.mine = set()  # ids of the queued song that is on
        self.resume = None  # (address, ids, song) of the list to go back to
        self.moved = -99.0  # when we last changed the song
        self.song, self.left = None, 1e9  # what is on, and for how many seconds
        self.done = None  # the song already dealt with
        self.shuffle = self.wrap = False

    def place(self, tid):  # 1 = next, 0 = not queued
        return next((n for n, (queued, _) in enumerate(self.items, 1) if queued == tid), 0)

    def toggle(self, tid, uri):  # add, or take out again -> True if added
        at = self.place(tid)
        if at:
            del self.items[at - 1]
        else:
            self.items.append((tid, uri))
        return not at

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
            ids = self.lib.songs(self.lib.ctx)
            self.resume = (self.lib.ctx, ids, song) if ids else None
        self.done, self.moved = song, time.monotonic()
        self.lib.changed()
        if self.items:
            tid, uri = self.items.pop(0)
            self.mine = self.lib.same(tid)
            self.play(tid, uri)
            return
        back, self.resume, self.mine = self.resume, None, set()
        tid = back and self.after(*back)
        if tid:
            self.play(tid, back[0])

    def follow(self, uri, ids, song):  # go on with this list, as Spotify will play nothing after the song
        self.resume, self.mine = (uri, ids, song), self.lib.same(song)

    def after(self, uri, ids, song):  # the song to go back to
        ok = lambda i: not self.lib.gone(i)
        if self.shuffle:
            rest = [i for i in ids if ok(i) and self.lib.real(i) != self.lib.real(song)]
            return random.choice(rest) if rest else None
        at = self.lib.where(song, ids)
        rest = ids if at is None else ids[at + 1 :]
        return next((i for i in [*rest, *(ids if self.wrap else ())] if ok(i)), None)
