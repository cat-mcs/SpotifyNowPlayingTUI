# SpotifyNowPlayingTUI

Now-playing terminal UI for Linux and macOS: synced lyrics, cover art, Spotify library and audio spectrum. Works with locally installed Spotify, no Spotify API needed.

![Four songs, each in the colours of its cover](docs/covers.png)

| ![Synced lyrics above the album](docs/lyrics.png) | ![Search results: artists, albums and songs](docs/search.png) |
|---|---|
| Lyrics (`y`) | Search (`3`) |

## Features

- **Any player** that supports MPRIS on Linux and Spotify or Music on macOS: track info, seek, volume, shuffle, repeat
- **Spectrum** in four styles, drawn from what your speakers are playing (Linux only)
- **Synced lyrics** from [lrclib.net](https://lrclib.net)
- **Cover art** sharp in terminals with the kitty graphics protocol and pixel art elsewhere
- **Spotify library**: playlists, folders, Liked Songs, saved albums, search, online search and a queue
- **Colours** from your terminal's theme and the album cover

## Install

Needs Python 3.8 or newer, and a [Nerd Font](https://www.nerdfonts.com) for the icons. The library needs the Spotify desktop app.

Linux also needs PyGObject. Pillow is for covers, [cava](https://github.com/karlstav/cava) for the spectrum:

| | |
|---|---|
| Fedora | `sudo dnf install python3-gobject python3-pillow cava` |
| Debian, Ubuntu | `sudo apt install python3-gi python3-pil cava` |
| Arch | `sudo pacman -S python-gobject python-pillow cava` |

macOS needs nothing else. When it asks whether your terminal may control Spotify, allow it.

```sh
git clone https://github.com/cat-mcs/SpotifyNowPlayingTUI.git
cd SpotifyNowPlayingTUI
./install.sh
```

Start it with `nowplaying`. If something is missing, `nowplaying --check` says what.

To update: `git pull && ./install.sh`. To remove: `./install.sh --remove`.

## Keys

| Key | Action |
|---|---|
| `space` | play / pause |
| `p` `n` | previous / next song |
| `,` `.` | back / forward 5 seconds |
| `-` `=` | volume |
| `z` `r` | shuffle / repeat |
| `v` `y` | spectrum / lyrics |
| `\` `\|` | next / previous spectrum style |
| `c` | cover colours: on, background too, off |
| `h` `j` `k` `l`, arrows | move, open and close folders |
| `g` `G` | top / bottom |
| `enter` | play the song, open the artist or album |
| `e`, `shift+enter` | queue the song, again to take it out |
| `o` | play the whole list |
| `1` `2` `3` `4` | playing now / playlists / search / albums |
| `/` | find in this list |
| `a` | playlist, album, artist of the current song |
| `0` | hide or show the library |
| `q` | quit |

The mouse works too. `nowplaying --line track` and `--line bar` print one line for status bars.

## Notes

- The library shows in windows of at least 100 columns or 30 rows.
- It is read from Spotify's own files and public web pages. Neither is documented, so a Spotify update can break it.
- The queue is nowplaying's own and only runs while it is open.
- On Linux, use nowplaying's `n` in Liked Songs, not the media keys: Spotify loses its place there.
- On macOS, Spotify can't repeat a single song, and its window may flicker when a song starts.
- Long discographies are incomplete.
- Free Spotify accounts, Snap and PulseAudio are untested.
- `NOWPLAYING_THEME` set to `mocha`, `macchiato`, `frappe` or `latte` uses that [Catppuccin](https://catppuccin.com) flavour instead of the terminal's colours.
- `NOWPLAYING_DEBUG=1` logs errors to `~/.cache/nowplaying-debug.log`.

Your library stays on your computer. Lyrics come from lrclib.net, covers, albums and artists from Spotify's website, and online searches also ask Deezer and MusicBrainz.

## Licence

[MIT](LICENSE). Not affiliated with Spotify.
