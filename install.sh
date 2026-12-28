#!/bin/sh
# Installs nowplaying for the current user, on Linux or macOS. No root needed.
#   ./install.sh             install or update
#   ./install.sh --remove    remove it again (settings and caches in ~/.cache/nowplaying-* stay)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
data=${XDG_DATA_HOME:-"$HOME/.local/share"}/nowplaying
bin=$HOME/.local/bin
os=$(uname -s)

if [ "${1:-}" = --remove ]; then
    rm -rf "$data/nowplaying"
    rmdir "$data" 2>/dev/null || true
    rm -f "$bin/nowplaying"
    echo "nowplaying removed"
    exit 0
fi

new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; }
has_gi() { "$1" -c 'import gi.repository.Gio' >/dev/null 2>&1; }

# Which Python. Linux: one that has PyGObject, which is usually the system's own. macOS: nothing beyond the
# standard library is needed, so a Python that stays put (Homebrew's or Apple's) before whatever is first in PATH,
# which may be a conda or pyenv one that changes with the folder or the environment.
path_python=$(command -v python3 2>/dev/null || true)
if [ "$os" = Darwin ]; then
    candidates="/opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 $path_python"
else
    candidates="/usr/bin/python3 $path_python /usr/bin/python3.14 /usr/bin/python3.13 /usr/bin/python3.12 \
/usr/bin/python3.11 /usr/bin/python3.10 /usr/bin/python3.9 /usr/local/bin/python3"
fi
python='' spare=''
for p in $candidates; do
    [ -x "$p" ] || continue
    # on a Mac without the Command Line Tools, /usr/bin/python3 only offers to install them
    if [ "$os" = Darwin ] && [ "$p" = /usr/bin/python3 ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
    new_enough "$p" || continue
    if [ "$os" != Darwin ] && ! has_gi "$p"; then
        spare=${spare:-$p}
        continue
    fi
    python=$p
    break
done
if [ -z "$python" ] && [ -n "$spare" ]; then
    python=$spare
    echo "note: no Python 3.9+ with PyGObject found; using $python, which can't talk to the player yet." >&2
    echo "      Fedora: sudo dnf install python3-gobject   Debian, Ubuntu: sudo apt install python3-gi" >&2
    echo "      Arch: sudo pacman -S python-gobject        openSUSE: sudo zypper install python3-gobject" >&2
fi
if [ -z "$python" ]; then
    echo "nowplaying needs Python 3.9 or newer." >&2
    [ "$os" = Darwin ] && echo "Install it with: xcode-select --install   (or: brew install python)" >&2
    exit 1
fi

mkdir -p "$data/nowplaying" "$bin"
rm -f "$data/nowplaying/"*.py
cp "$here/nowplaying/"*.py "$data/nowplaying/"
cache=${XDG_CACHE_HOME:-"$HOME/.cache"}
rm -f "$cache/nowplaying-library.jsonl" "$cache/nowplaying-library.stamp" # from versions before SQLite
cat > "$bin/nowplaying" <<EOF
#!$python
import sys

sys.path.insert(0, "$data")
from nowplaying.app import main

main()
EOF
chmod 755 "$bin/nowplaying"
# the commit this is, for --version and --check, and so for bug reports
git -C "$here" describe --always --dirty >"$data/nowplaying/build.txt" 2>/dev/null || rm -f "$data/nowplaying/build.txt"

echo "installed: $bin/nowplaying (Python $("$python" -c 'import platform; print(platform.python_version())'), $python)"
case ":$PATH:" in
*":$bin:"*) ;;
*)
    # shellcheck disable=SC2016  # meant literally: the line goes into the shell's startup file
    add='export PATH="$HOME/.local/bin:$PATH"'
    case "${SHELL:-}" in
    */zsh) fix="echo '$add' >> ~/.zshrc" ;;
    */bash) fix="echo '$add' >> ~/$([ "$os" = Darwin ] && echo .bash_profile || echo .bashrc)" ;;
    */fish) fix="fish_add_path ~/.local/bin" ;;
    *) fix="add  $add  to your shell's startup file" ;;
    esac
    echo "note: $bin is not in your PATH. To fix that, run this once and open a new terminal:"
    echo "      $fix"
    echo "      (or start it as $bin/nowplaying)"
    ;;
esac
"$bin/nowplaying" --check
