# SpotifyNowPlayingTUI

A now-playing pane for the Linux terminal: live spectrum, synced lyrics, cover art and your Spotify library. It works with the Spotify app you already have running, so there is no login, no API key and no developer account.

![nowplaying beside a playlist, with one song queued](docs/screenshot.png)

## Features

- **Any player** that supports MPRIS (Spotify, Firefox, VLC, mpv, …): track info, seek, volume, shuffle, repeat
- **Spectrum** in four styles, drawn from what your speakers are playing
- **Synced lyrics** from [lrclib.net](https://lrclib.net)
- **Cover art**, sharp in terminals with the kitty graphics protocol and as coloured blocks elsewhere

With the Spotify desktop app there is also a library:

- Your playlists, folders and Liked Songs
- Search that copes with accents, punctuation and typos, over every song the app has stored
- Online search, artists and albums, showing only what can be played in your country
- A queue, and songs that are not available are marked instead of skipped over

It takes its colours from your terminal's theme, light or dark, spectrum included. See [Colours](#colours).

## Requirements

- Linux, Python 3.10 or newer, and PyGObject
- [cava](https://github.com/karlstav/cava) for the spectrum (PipeWire or PulseAudio)
- Pillow for covers
- A [Nerd Font](https://www.nerdfonts.com) for the icons
- For the library: the official Spotify desktop app (Flatpak, distribution package or Snap)

| Distribution | Command |
|---|---|
| Fedora | `sudo dnf install python3-gobject python3-pillow cava` |
| Debian, Ubuntu | `sudo apt install python3-gi python3-pil cava` |
| Arch | `sudo pacman -S python-gobject python-pillow cava` |

## Install

```sh
git clone https://github.com/cat-mcs/SpotifyNowPlayingTUI.git
cd SpotifyNowPlayingTUI
./install.sh
```

This installs for your user only, into `~/.local`. Run it again after `git pull` to update; `./install.sh --remove` uninstalls. To use pipx instead: `pipx install --system-site-packages .`, so that it finds your distribution's PyGObject.

The command is `nowplaying`. If something is missing, `nowplaying --check` shows what was found. The library needs a window of at least 100 columns or 30 rows.

## Keys

| Key | Action |
|---|---|
| `space` | play / pause |
| `p` `n` | previous / next song (`n` plays the queue first) |
| `,` `.` | back / forward 5 seconds |
| `-` `=` | volume |
| `z` `r` | shuffle / repeat |
| `v` `y` | spectrum / lyrics |
| `c` | colours from the album cover: on, with the background too, off |
| `\` `\|` | next / previous spectrum style |
| `h` `j` `k` `l`, arrows | move; `h` / `l` also close and open folders |
| `g` `G` | top / bottom of the list |
| `enter` | play the song, open the artist or album |
| `e`, `shift+enter` | queue the song, again to take it out |
| `o` | play the whole list |
| `1` `2` `3` | playing now / playlists / search |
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

Press `c` once more and the background takes the cover's hue too, as light as your theme's, with a soft glow behind the song's details. This needs a terminal that tells nowplaying its colours and lets it set its background (kitty, iTerm2, WezTerm, Ghostty, GNOME Terminal and most others); your own background comes back when nowplaying quits or is suspended. A third `c` turns the cover's colours off. nowplaying remembers which you chose.

## How it works

| File | Job |
|---|---|
| `app.py` | layout, keys, main loop |
| `player.py` | talks to the player over D-Bus (MPRIS) |
| `cava.py`, `designs.py` | spectrum data and styles |
| `theme.py` | colours, from the terminal's theme and the album cover |
| `extras.py` | cover art and lyrics |
| `library.py` | the library pane |
| `spotify_db.py`, `protobuf.py` | read the Spotify app's local database; never write to it |
| `search.py` | search over that data |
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
- Long discographies are incomplete: the public pages list only part of them.
- Choosing a specific song may not work with a free Spotify account; this has not been tested.
- In daily use on Fedora with PipeWire, Konsole and the Flatpak version of Spotify. The Snap version and PulseAudio are supported but untested.

## Development

```sh
python3 -m unittest        # uses a fake player, never touches your music or the network
ruff check . && ruff format --check .
```

When something does not work, `NOWPLAYING_DEBUG=1 nowplaying` writes what went wrong to `~/.cache/nowplaying-debug.log`.

## Licence

[MIT](LICENSE). This is an unofficial project, not affiliated with or endorsed by Spotify.
