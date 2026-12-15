"""The spectrum's data: runs cava (https://github.com/karlstav/cava) and keeps it running."""

import os
import shutil
import subprocess
import tempfile
import threading
import time

from .common import MAC

CONFIG = """[general]
framerate = 60
bars = {bars}
[input]
method = {method}
source = auto
[output]
method = raw
raw_target = /dev/stdout
data_format = ascii
ascii_max_range = {top}
bar_delimiter = 59
frame_delimiter = 10
channels = {channels}
mono_option = average
[smoothing]
monstercat = 1
noise_reduction = 70
"""


HINT = "install cava with your package manager"


def available():  # never on macOS: cava there hears only a loopback device, not what the speakers play
    return bool(shutil.which("cava")) and not MAC


def runtime(name):
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", name)


def methods():  # sound systems to try, the likeliest first
    return ["pipewire", "pulse"] if os.path.exists(runtime("pipewire-0")) else ["pulse", "pipewire"]


def launch(bars, top, stereo, method):
    # settings of its own (mkstemp: a new name, readable by the user only), so that two copies of nowplaying
    # never read each other's. cava reads them on starting: they go once it sends frames (see read), or stops
    fd, path = tempfile.mkstemp(
        prefix="nowplaying-cava-", suffix=".conf", dir=os.environ.get("XDG_RUNTIME_DIR")
    )
    with open(fd, "w") as f:
        f.write(CONFIG.format(bars=bars, top=top, method=method, channels="stereo" if stereo else "mono"))
    try:
        p = subprocess.Popen(
            ["cava", "-p", path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        forget(path)
        raise
    p.conf = path
    return p


def forget(path):
    try:
        os.unlink(path)
    except (OSError, TypeError):
        pass


class Cava:
    QUIET = 3  # cava sends frames even in silence; none for this long = it hangs
    methods = None  # shared: the one that worked last is tried first

    def __init__(self, bars, top, stereo):
        if not Cava.methods:
            Cava.methods = methods()
        self.args = bars * (2 if stereo else 1), top, stereo
        self.bars, self.stereo = bars, stereo
        self.proc = None
        self.pause = 0.2
        self.start()

    def start(self):
        self.buf = b""
        self.worked = False
        self.seen = time.monotonic()
        self.retry = None
        try:
            self.proc = launch(*self.args, Cava.methods[0])
        except OSError:
            self.lost()

    def stop(self):  # without waiting for it to finish
        p, self.proc = self.proc, None
        if not p:
            return

        def reap():
            try:
                p.wait(2)
            except Exception:
                p.kill()
                p.wait()
            p.stdout.close()
            forget(getattr(p, "conf", None))

        p.terminate()
        threading.Thread(target=reap, daemon=True).start()

    def lost(self):  # e.g. PipeWire was restarted: try again, less and less often
        if not self.worked:
            Cava.methods = Cava.methods[1:] + Cava.methods[:1]  # perhaps this cava or system lacks that one
        self.stop()
        self.retry = time.monotonic() + self.pause
        self.pause = min(15, self.pause * 2)

    def check(self):
        now = time.monotonic()
        if self.retry and now >= self.retry:
            self.start()
        elif self.proc and now - self.seen > self.QUIET:
            self.lost()

    def read(self):  # -> (top, bottom) bar heights of the newest frame, or None
        chunk = os.read(self.proc.stdout.fileno(), 65536)
        if not chunk:
            self.lost()
            return None
        self.seen = time.monotonic()
        if getattr(self.proc, "conf", None):  # it sends frames, so it has read its settings: they can go
            forget(self.proc.conf)
            self.proc.conf = None
        *frames, self.buf = (self.buf + chunk).split(b"\n")
        if not frames:
            return None
        try:
            vals = [max(1, int(x)) for x in frames[-1].split(b";") if x]
        except ValueError:
            return None
        if len(vals) != self.args[0]:
            return None
        self.pause = 1
        self.worked = True
        # cava lists the left channel reversed (bass in the middle), then the right
        return (vals[self.bars - 1 :: -1], vals[self.bars :]) if self.stereo else (vals, vals)
