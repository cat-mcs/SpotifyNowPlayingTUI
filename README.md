# SpotifyNowPlayingTUI

Now-playing terminal UI for Linux and macOS: synced lyrics, cover art, Spotify library and audio spectrum. Works with locally installed Spotify, no Spotify API needed.

## Features

- **Any player** that supports MPRIS on Linux and Spotify or Music on macOS: track info, seek, volume, shuffle, repeat
- **Spectrum** in four styles, drawn from what your speakers are playing (Linux only)
- **Synced lyrics** from [lrclib.net](https://lrclib.net)
- **Cover art** sharp in terminals with the kitty graphics protocol and pixel art elsewhere

With the Spotify desktop app there is also a library:

- Your playlists, folders and Liked Songs, and in a second tab the albums, EPs and singles you saved
- Search that copes with accents, punctuation and typos, over every song the app has stored
- Online search, artists and albums, showing only what can be played in your country
- A queue, and songs that are not available are marked instead of skipped over

It takes its colours from your terminal's theme, light or dark, spectrum included. See [Colours](#colours).

## Screens

| | |
|---|---|
| ![A playlist, with the stereo spectrum and two songs queued](docs/playlist.png) **A playlist**, with two songs queued (`2`, `e`) | ![Liked Songs, with the led spectrum](docs/liked.png) **Liked Songs**, with the `led` spectrum (`\`) |
| ![Synced lyrics above the album](docs/lyrics.png) **Synced lyrics** in place of the spectrum (`y`, and `v` to go back) | ![Search results: artists, albums and songs](docs/search.png) **Search**: artists, albums and songs (`3`), with the `lattice-fill` spectrum |
| ![An artist's popular songs and albums](docs/artist.png) **An artist**, opened from the search (`l`) | ![The spectrum over the whole window](docs/spectrum.png) **Library hidden**: the spectrum takes the room (`0`) |
| ![The library over the whole window, without a spectrum](docs/compact.png) **No spectrum**: the library takes the room (macOS, or Linux without cava) | |

The colours are those of each album cover: see below.

## Requirements

- Python 3.9 or newer
- A [Nerd Font](https://www.nerdfonts.com) for the icons
- For the library: the official Spotify desktop app

### Linux

- PyGObject, to talk to the player
- [cava](https://github.com/karlstav/cava) for the spectrum (PipeWire or PulseAudio)
- Pillow for covers
- Spotify as Flatpak, distribution package or Snap

| Distribution | Command |
|---|---|
| Fedora | `sudo dnf install python3-gobject python3-pillow cava` |
| Debian, Ubuntu | `sudo apt install python3-gi python3-pil cava` |
| Arch | `sudo pacman -S python-gobject python-pillow cava` |

### macOS

Nothing beyond Python: the one from the Command Line Tools (`xcode-select --install`) will do, or Homebrew's. Covers are read with `sips`, which comes with macOS, or with Pillow if it is installed.

The first time, macOS asks whether your terminal may control Spotify (or Music). Allow it; to change your mind later, see System Settings › Privacy & Security › Automation. There is no spectrum on macOS.

## Install

```sh
git clone https://github.com/cat-mcs/SpotifyNowPlayingTUI.git
cd SpotifyNowPlayingTUI
./install.sh
```

This installs for your user only, into `~/.local`. Run it again after `git pull` to update; `./install.sh --remove` uninstalls. To use pipx instead: `pipx install --system-site-packages .` (on Linux, the flag lets it find your distribution's PyGObject).

The command is `nowplaying`. If something is missing, `nowplaying --check` shows what was found. The library needs a window of at least 100 columns or 30 rows.

## Keys

| Key | Action |
|---|---|
| `space` | play / pause |
| `p` `n` | previous / next song (`n` plays the queue first) |
| `,` `.` | back / forward 5 seconds |
| `-` `=` | volume |
| `z` `r` | shuffle / repeat |
| `v` `y` | spectrum (Linux) / lyrics |
| `c` | colours from the album cover: on, with the background too, off |
| `\` `\|` | next / previous spectrum style (Linux) |
| `h` `j` `k` `l`, arrows | move; `h` / `l` also close and open folders |
| `g` `G` | top / bottom of the list |
| `enter` | play the song, open the artist or album |
| `e`, `shift+enter` | queue the song, again to take it out |
| `o` | play the whole list |
| `1` `2` `3` `4` | playing now / playlists / search / albums |
| `/` | find in this list |
| `a` | playlist, album, artist of the current song |
| `0` | hide or show the library |
| `q` | quit (`ctrl+z` suspends, as anywhere) |

To search everything, press `3`, type, then `enter`. The mouse works too: click, scroll, or click on the time and volume bars.

`nowplaying --line track` and `--line bar` print one line for status bars and fetch tools.

## Colours

![The same window in Catppuccin Mocha, Solarized Light, Gruvbox Dark and Vapor](docs/themes.png)

nowplaying asks the terminal for its colours when it starts, so after changing the theme, start it again. The four [Catppuccin](https://catppuccin.com) flavours are recognised and use their official shades. Terminals that do not answer get Catppuccin Mocha.

To pick one yourself, set `NOWPLAYING_THEME` to `mocha`, `macchiato`, `frappe` or `latte`.

While a song plays, its cover tints the theme: titles, labels, bars and the spectrum take the cover's main colour, at the lightness and saturation of your theme, so the result still looks like your theme. The background stays as it is, and so do the green and yellow of playing and paused. Black-and-white covers leave the theme alone, and the colours fade over half a second when the song changes.

Press `c` once more and the background takes the cover's hue too, as light as your theme's (a translucent window stays translucent). This needs a terminal that tells nowplaying its colours and lets it set its background (kitty, Konsole, iTerm2, WezTerm, Ghostty, GNOME Terminal and most others); your own background comes back when nowplaying quits or is suspended. A third `c` turns the cover's colours off. nowplaying remembers which you chose.

![One song three times: the theme's own colours, the cover's colours, and the cover's colours with the background](docs/cover-modes.png)

*The three settings of `c`: off, on, and with the background too.*

![Four albums, each with the window in its cover's colours](docs/covers.png)

*Four covers, with the background too.*

## How it works

| File | Job |
|---|---|
| `app.py` | layout, keys, main loop |
| `player.py` | the player, in MPRIS terms: what is playing, the controls |
| `dbus.py` | Linux: MPRIS over D-Bus, through PyGObject |
| `mac.py` | macOS: the same questions as Apple events to Spotify and Music, through `osascript` |
| `cava.py`, `designs.py` | spectrum data and styles (Linux) |
| `theme.py` | colours, from the terminal's theme and the album cover |
| `extras.py` | cover art and lyrics |
| `pane.py` | the library pane: its two columns, keys and mouse |
| `library.py` | the list Spotify is playing from, and the titles of its songs |
| `spotify_db.py`, `protobuf.py` | copy your library out of the Spotify app's database, which is never written to |
| `search.py` | that copy, and the search over it |
| `online.py` | online search, artists and albums |
| `upnext.py` | the queue |

### Privacy

Your library stays on your computer, in `~/.cache/nowplaying-*`. These services are contacted:

- `lrclib.net`: title, artist, album and length of the current song, while lyrics are open
- `open.spotify.com` and Spotify's image server: the current song's cover, album and artist, and the lists and pages you open
- `api.deezer.com` and `musicbrainz.org`: the words of an online search, to find out what they mean

### Limits

- The library relies on undocumented Spotify files and web pages. A Spotify update can break it; playback controls, spectrum and lyrics do not depend on it.
- Spotify offers no way to add to its own queue from outside, so the queue lives in nowplaying and only runs while it is open.
- On Linux, Spotify can't start a chosen song inside Liked Songs, so nowplaying plays the songs after it too. Its own next key (`n`) follows your Liked Songs; the one in Spotify and the media keys do not. Playing the whole list with shuffle on is Spotify's own doing, and works everywhere.
- Long discographies are incomplete: the public pages list only part of them.
- Choosing a specific song may not work with a free Spotify account; this has not been tested.
- The library is for Spotify only. With another player on Linux there are the controls and lyrics, and the cover where the player gives one. With Music on macOS there are the controls and lyrics, but no cover.
- On macOS, Spotify repeats the whole list but not a single song: it offers no way to ask for that from outside, so `r` goes between off and repeat all.
- On macOS, Spotify comes to the front whenever it is told to play a song. nowplaying hands the focus straight back, so the window may flicker for a moment.
- In daily use on Fedora with PipeWire, Konsole and the Flatpak version of Spotify, and on macOS with kitty. The Snap version and PulseAudio are supported but untested.

## Development

```sh
python3 -m unittest        # uses a fake player, never touches your music or the network
ruff check . && ruff format --check .
```

When something does not work, `NOWPLAYING_DEBUG=1 nowplaying` writes what went wrong to `~/.cache/nowplaying-debug.log`.

## Licence

[MIT](LICENSE). This is an unofficial project, not affiliated with or endorsed by Spotify.
