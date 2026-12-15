#!/bin/sh
# Installs nowplaying for the current user. No root needed.
#   ./install.sh             install or update
#   ./install.sh --remove    remove it again (settings and caches in ~/.cache/nowplaying-* stay)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
data=${XDG_DATA_HOME:-"$HOME/.local/share"}/nowplaying
bin=$HOME/.local/bin

if [ "${1:-}" = --remove ]; then
    rm -rf "$data/nowplaying"
    rmdir "$data" 2>/dev/null || true
    rm -f "$bin/nowplaying"
    echo "nowplaying removed"
    exit 0
fi

# the system's own Python is the one that has PyGObject
python=/usr/bin/python3
[ -x "$python" ] || python=$(command -v python3) || { echo "nowplaying needs Python 3.10 or newer" >&2; exit 1; }
"$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "nowplaying needs Python 3.10 or newer" >&2; exit 1; }

mkdir -p "$data/nowplaying" "$bin"
rm -f "$data/nowplaying/"*.py
cp "$here/nowplaying/"*.py "$data/nowplaying/"
cat > "$bin/nowplaying" <<EOF
#!$python
import sys

sys.path.insert(0, "$data")
from nowplaying.__main__ import main

main()
EOF
chmod 755 "$bin/nowplaying"
# the commit this is, for --version and --check, and so for bug reports
git -C "$here" describe --always --dirty >"$data/nowplaying/build.txt" 2>/dev/null || rm -f "$data/nowplaying/build.txt"

echo "installed: $bin/nowplaying"
case ":$PATH:" in *":$bin:"*) ;; *) echo "note: $bin is not in your PATH" ;; esac
"$bin/nowplaying" --check
