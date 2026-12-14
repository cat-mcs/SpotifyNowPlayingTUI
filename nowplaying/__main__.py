"""Entry point: checks the one hard requirement, then starts the app."""

import sys

NO_GI = """nowplaying needs PyGObject to talk to your music player. Install it with your package manager:
  Fedora         sudo dnf install python3-gobject
  Debian/Ubuntu  sudo apt install python3-gi
  Arch           sudo pacman -S python-gobject"""


def main():
    try:
        import gi.repository.Gio  # noqa: F401
    except ImportError:
        sys.exit(NO_GI)
    from .app import main

    main()


if __name__ == "__main__":
    main()
