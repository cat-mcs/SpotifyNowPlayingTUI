import base64
import json

from nowplaying import common, library, online, search

from . import Case, FakeTime, at_once, never, tid

BAND, LP, GONE, OTHER = (tid(name) for name in ("band", "lp", "gone", "other"))


def items(*things):
    return dict(items=things)


def release(id_, name, kind, year, plays=True):
    about = dict(uri="spotify:album:" + id_, name=name, type=kind, date=dict(year=year))
    return dict(releases=items(dict(about, playability=dict(playable=plays))))


def song(n, name):
    by = items(dict(profile=dict(name="Band")))
    about = dict(
        uri="spotify:track:" + tid(n), name=name, artists=by, albumOfTrack=dict(uri="spotify:album:" + LP)
    )
    return dict(track=about)


ARTIST = dict(
    profile=dict(name="Band"),
    discography=dict(
        albums=items(release(LP, "LP", "ALBUM", 2001), release(GONE, "Gone", "ALBUM", 2002, plays=False)),
        singles=items(release(tid("ep"), "First", "EP", 1999)),
        topTracks=items(song(1, "Hit"), song(2, "Blocked")),
    ),
    relatedContent=dict(
        relatedArtists=items(dict(uri="spotify:artist:" + OTHER, profile=dict(name="Other")))
    ),
)
SONGS = [
    dict(uri="spotify:track:" + tid(n), title=title, subtitle="Band", duration=1000)
    for n, title in ((1, "Hit"), (3, "Deep"))
]
band = dict(artist=dict(name="Band"), album=dict(title="LP (Deluxe)"))
WEB = {  # Spotify's own data is wrapped up below
    f"https://open.spotify.com/artist/{BAND}": ARTIST,
    f"https://open.spotify.com/embed/album/{LP}": dict(name="LP", trackList=SONGS),
    "https://api.deezer.com/search/artist": dict(data=[dict(id=7, name="Band"), dict(id=8, name="Nobody")]),
    "https://api.deezer.com/search/album": dict(data=[dict(band, title="LP (Deluxe)")]),
    "https://api.deezer.com/search": dict(
        data=[dict(band, title="Deep"), dict(band, title="Hit (feat. X)"), dict(band, title="Unknown")]
    ),
    "https://musicbrainz.org/ws/2/url": dict(relations=[dict(artist=dict(id="mb"))]),
    "https://musicbrainz.org/ws/2/artist/mb": dict(
        relations=[dict(url=dict(resource="https://open.spotify.com/artist/" + BAND))]
    ),
}


def fetch(url, *_, **query):
    if url not in WEB:
        raise OSError(url)
    data = WEB[url]
    if "/embed/" in url:
        for name in ("entity", "data", "state", "pageProps", "props"):
            data = {name: data}
        return f'<script id="__NEXT_DATA__" type="x">{json.dumps(data)}</script>'.encode()
    if "open.spotify" in url:
        uri = "spotify:" + ":".join(url.split("/")[-2:])
        state = json.dumps(dict(entities=dict(items={uri: data}))).encode()
        return b'<script id="initialState" type="x">' + base64.b64encode(state) + b"</script>"
    return json.dumps(data).encode()


class OnlineTest(Case):
    def setUp(self):
        self.patch(search, background=never, LIBRARY="/nowhere")
        self.addCleanup(common.save_text, "tracks.json", "")
        self.patch(library, background=never, fetch=fetch)
        self.patch(online, background=at_once, fetch=fetch, time=FakeTime())
        self.lib = library.Library()
        self.lib.blocked.add(tid(2))
        self.web = online.Web(self.lib)

    def names(self, *page):
        return [row["name"] for row in self.web.page(*page)["rows"]]

    def test_search(self):  # what Deezer finds, as far as Spotify has it: here through MusicBrainz's link
        found = ["artists", "Band", "albums", "LP", "songs", "Hit", "Deep"]
        self.assertEqual(self.names("find", "band"), found)  # the best known songs lead
        self.assertEqual(self.names("find", "deep"), [*found[:5], "Deep", "Hit"])

    def test_artist(self):
        releases = "albums  1", "LP", "singles and EPs  1", "First"
        self.assertEqual(
            self.names("artist", BAND), ["popular", "Hit", *releases, "similar artists", "Other"]
        )

    def test_album(self):
        self.assertEqual(self.names("album", LP), ["Hit", "Deep"])

    def test_offline(self):
        saved = "spotify:album:" + OTHER  # the app knows none of its songs
        self.lib.local.lists[saved] = self.lib.local.saved[saved] = "Saved", []
        for kind in ("artist", "album"):
            page = self.web.page(kind, OTHER)
            self.assertEqual((page["rows"], page["note"]), ([], "could not reach the online catalogue"))
            self.assertIs(self.web.page(kind, OTHER), page)
            online.time.now += 6  # then it is tried again
            self.assertIsNot(self.web.page(kind, OTHER), page)
