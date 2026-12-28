import json
import re

from nowplaying import common, library, pane, search, upnext

from . import Case, FakeTime, at_once, never, spotify, tid
from .spotify import FAR, LAST, LIKED, MIX, QUIET


class PaneTest(Case):
    @classmethod
    def setUpClass(cls):
        spotify.save_library()
        spotify.read()

    def setUp(self):
        self.time = FakeTime()
        self.patch(search, background=never)
        self.patch(library, background=never, time=self.time)
        self.patch(pane, background=at_once, time=self.time)
        self.patch(upnext, time=self.time)
        for name in ("tab", "closed.json"):
            self.addCleanup(common.save_text, name, "")
        self.lib, self.sent = library.Library(), []
        self.lib.local.take()
        self.pane = pane.Pane(self.lib, lambda *a: self.sent.append(a[:2]))
        self.queue = self.pane.queue
        self.pane.show("open", MIX)
        self.pane.point()
        self.draw()

    def draw(self):
        return [re.sub(r"\x1b\[[\d;]*[mG]", "", line) for line in self.pane.draw(100, 14, True)]

    def screen(self):
        return "\n".join(self.draw())

    def on(self, n, key):  # with the nth song of the list selected
        self.pane.sel = n - 1
        self.pane.key(key)

    def played(self):  # what the player was asked for since the last look
        sent, self.sent = self.sent, []
        return sent

    def names(self):
        return [e["name"] for e in self.pane.side()]

    def test_unavailable_song(self):
        self.assertNotIn("n/a", self.draw()[3])
        self.assertIn("n/a", self.draw()[4])
        self.on(3, "enter")
        self.assertEqual(self.played(), [])
        self.assertIn("not available", self.draw()[-1])
        self.on(2, "enter")
        self.assertEqual(self.played(), [(tid(2), MIX)])

    def test_lines_fill_their_width(self):
        for line in self.draw():
            self.assertLessEqual(common.width(line), 100)

    def test_copy_is_found_in_the_list(self):
        self.lib.ctx, self.pane.cur = MIX, tid(44)
        self.assertEqual(self.pane.playing_row(self.pane.view()), 3)

    # ---- the queue ----
    def tick(self, n, left, wait=0):
        self.time.now += wait
        self.queue.tick(tid(n), left, False, "None", True)

    def test_queue(self):
        self.lib.ctx = MIX
        self.tick(5, 100)
        for n in (8, 9, 1):  # the last can't be played
            self.on(n, "queue")
        self.assertEqual(self.queue.items, [(tid(8), MIX), (tid(9), MIX)])
        self.assertIn("next 1", self.draw()[9])
        self.tick(5, 20)
        self.assertEqual(self.played(), [])
        self.tick(5, 0.8)
        self.tick(5, 0.5)
        self.assertEqual(self.played(), [(tid(8), MIX)])  # once only
        self.tick(8, 100, wait=9)
        self.assertTrue(self.queue.skip())  # the n key
        self.assertEqual(self.played(), [(tid(9), MIX)])
        self.tick(9, 100, wait=9)
        self.tick(9, 0.1)
        self.assertEqual(self.played(), [(tid(6), MIX)])  # back to the playlist
        self.tick(6, 100, wait=9)
        self.tick(6, 0.1)
        self.assertEqual((self.played(), self.queue.skip()), ([], False))

    def test_next_twice_in_a_hurry(self):
        self.lib.ctx = MIX
        self.tick(5, 100)
        self.on(8, "queue")
        self.assertTrue(self.queue.skip())
        self.lib.ctx = "elsewhere"
        self.assertTrue(self.queue.skip())
        self.assertEqual(self.played()[1], (tid(6), MIX))

    def test_queue_with_crossfade(self):  # the next song starts early
        self.lib.ctx = MIX
        self.tick(5, 8)
        self.on(8, "queue")
        self.tick(6, 200)
        self.assertEqual(self.played(), [(tid(8), MIX)])
        self.tick(8, 0.1, wait=9)
        self.assertEqual(self.played(), [(tid(6), MIX)])

    def test_queue_screen(self):
        self.on(8, "e")
        self.on(8, "e")  # out again
        self.assertEqual(self.queue.items, [])
        self.on(8, "e")
        self.pane.show("queue")
        self.pane.point()
        lines = self.draw()
        self.assertIn("Queue  1", lines[3])
        self.assertIn("Song 8", lines[2])
        self.pane.key("enter")
        self.assertEqual(self.played(), [(tid(8), MIX)])
        self.draw()
        self.assertEqual(self.pane.mode, "now")

    def test_liked_songs_go_on(self):  # Spotify on Linux plays nothing after one of them: the queue does
        self.patch(pane, alone=lambda uri: uri == LIKED)
        self.pane.play(tid(5), LIKED)
        self.tick(5, 100)
        self.assertEqual(self.played(), [(tid(5), LIKED)])
        self.tick(5, 1)
        self.assertEqual(self.played(), [(tid(6), LIKED)])  # song 1 can't be played
        self.tick(6, 100, wait=9)
        self.assertTrue(self.queue.skip())
        self.assertEqual(self.played(), [(tid(8), LIKED)])
        self.tick(9, 100, wait=9)  # something else was picked: leave it alone
        self.tick(9, 1)
        self.assertEqual((self.played(), self.queue.skip()), ([], False))
        self.pane.play(None, LIKED)
        self.assertEqual(self.played(), [(tid(5), LIKED)])  # the whole list, in order

    # ---- the search ----
    def test_search(self):
        find = lambda q: [s["name"] for s in self.lib.local.search(q)[0].get("songs", ())]
        for q, name in {
            "beyonce": "Halo",
            "halo beyonce": "Halo",
            "sigur ros": "Hoppípolla",
            "jay z": "99 Problems",
            "jayz": "99 Problems",
            "dont": "Don't",
        }.items():
            self.assertEqual(find(q)[:1], [name], q)
        self.assertNotIn("Lost One", find("jay-z"))  # not available
        self.assertEqual((find("zzzz"), find("'\"*?[")), ([], []))
        found, fixed = self.lib.local.search("radiohed")
        self.assertEqual((fixed, found["artists"][0]["name"]), ("radiohead", "Radiohead"))
        self.assertEqual([a["name"] for a in self.lib.local.search("takk")[0]["albums"]], ["Takk..."])

    def test_search_keeps_the_screen_moving(self):  # it can take a second: never wait for it
        jobs = []
        self.patch(pane, background=lambda *job: jobs.append(job))
        for k in ("3", *"beyonce"):
            self.pane.key(k)
            self.assertNotIn("Halo", self.screen())
        self.assertEqual(len(jobs), 1)
        at_once(*jobs[0])
        self.assertIn("Halo", self.screen())

    # ---- the left column ----
    def test_folders(self):
        p, folder = self.pane, ["years", "2024", "old", "1999"]
        p.focus, before = "side", self.names()[:4]
        self.assertEqual(before, ["Playing now", "Search", "Liked Songs", "Mix"])
        self.assertEqual(self.names()[4:], [*folder, "Last"])
        p.ssel = 7
        p.key("h")
        self.assertEqual(p.picked()["name"], "old")  # up to its folder
        p.key("h")
        self.assertEqual(self.names()[4:], [*folder[:3], "Last"])
        p.key("h")
        p.key("h")
        self.assertEqual(self.names()[4:], ["years", "Last"])
        self.assertIn("▸ years", self.screen())
        self.lib.local.taken = "a newer one"
        self.assertEqual(p.picked()["name"], "years")  # a refresh does not move the selection
        self.assertEqual(json.loads(common.load_text("closed.json")), ["years", "years/old"])
        p.key("enter")
        self.assertEqual(self.names()[4:], [*folder[:3], "Last"])
        p.ssel += 2
        p.key("l")
        self.assertIn("1999", self.names())

    def test_albums_tab(self):
        p = self.pane
        p.key("4")
        self.assertEqual((p.tab, p.focus, self.names()[2:]), ("albums", "side", ["Quiet", "Far"]))
        self.assertEqual(p.opened, QUIET)  # the playlist that was open gives way to the first album
        for text in ("Quiet  Band", "EP  Quiet", "Song 5"):
            self.assertIn(text, self.screen())
        p.key("o")
        self.assertEqual(self.played(), [(None, QUIET)])
        p.key("j")  # the app's database doesn't have its songs: its page is asked for
        self.assertIn("Loading…", self.screen())
        self.assertEqual(self.lib.asked, FAR)
        self.lib.pages[FAR] = self.time.now, ("Far", [tid(201)])
        self.lib.local.load([tid(201)])
        self.lib.changed()
        self.assertIn("Hoppípolla", self.screen())
        for k in "/oth":  # by artist too
            p.key(k)
        self.assertEqual(self.names(), ["Far"])
        p.key("esc")
        p.key("2")
        self.assertEqual((p.tab, p.picked()["name"], p.opened), ("playlists", "Liked Songs", LIKED))
        p.click(12, 0)  # the tabs, at the top of the column
        self.assertEqual(p.tab, "albums")
        p.click(3, 0)
        self.assertEqual((p.tab, common.load_text("tab")), ("playlists", "playlists"))

    def test_tabs_of_different_lengths(self):  # the row selected in one may be past the end of the other
        p = self.pane
        p.show("now")
        p.focus, p.ssel = "side", 6  # a folder
        p.key("4")
        self.assertEqual(p.picked()["name"], "Playing now")
        self.draw()
        p.key("2")
        p.show("open", LAST)
        p.point()
        self.lib.local.saved = {}
        p.key("4")
        self.assertEqual(self.names(), ["Playing now", "Search"])
        self.draw()

    def test_open_list_disappears(self):
        p, local = self.pane, self.lib.local
        p.focus = "side"
        p.show("open", LAST)
        p.point()
        local.rows, local.taken = local.rows[:2], "a newer one"
        del local.lists[LAST]
        self.lib.changed()
        self.draw()
        self.assertEqual(p.mode, "now")
        p.key("k")
        self.draw()

    def test_list_gets_shorter(self):  # between two draws, with its last song selected
        for k in ("enter", "e", "o", "a", "l"):
            self.on(9, "j")
            self.lib.local.lists[MIX] = "Mix", []
            self.pane.key(k)
        self.assertEqual((self.played(), self.queue.items), ([(None, MIX)], []))

    def test_typing_stops_when_the_pane_goes(self):
        p = self.pane
        p.focus = "side"
        p.key("/")
        p.key("x")
        p.stop_typing()
        self.assertEqual((p.typing, p.sfilter), (None, ""))
        self.assertFalse(p.key("q"))  # the player's key again
