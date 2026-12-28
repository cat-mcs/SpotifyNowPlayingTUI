"""The spectrum's data: runs cava (https://github.com/karlstav/cava) and keeps it running."""

import collections
import os
import shutil
import subprocess
import tempfile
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
    return not MAC and bool(shutil.which("cava"))


def sound_systems():  # the likeliest first
    pipewire = os.path.exists(os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "pipewire-0"))
    return collections.deque(["pipewire", "pulse"] if pipewire else ["pulse", "pipewire"])


class Cava:
    QUIET = 3  # it sends frames even in silence: none for so many seconds means it hangs
    methods = sound_systems()  # shared, so the one that worked last is tried first

    def __init__(self, bars, top, stereo):
        self.bars, self.top, self.stereo = bars, top, stereo
        self.proc = None
        self.pause = 0.2
        self.start()

    def start(self):
        self.buf, self.worked, self.retry = b"", False, None
        self.seen = time.monotonic()
        settings = CONFIG.format(
            bars=self.bars * (2 if self.stereo else 1),
            top=self.top,
            channels="stereo" if self.stereo else "mono",
            method=self.methods[0],
        )
        with tempfile.TemporaryFile("w") as f:  # it has no name, so there is nothing to clean up
            f.write(settings)
            f.seek(0)
            try:
                self.proc = subprocess.Popen(
                    ["cava", "-p", f"/dev/fd/{f.fileno()}"],
                    pass_fds=[f.fileno()],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except OSError:
                self.lost()

    def stop(self):
        if self.proc:
            self.proc.kill()
            self.proc.communicate()
            self.proc = None

    def lost(self):  # e.g. PipeWire was restarted: try again, less and less often
        if not self.worked:
            self.methods.rotate()  # perhaps this cava or system lacks that one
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
        *frames, self.buf = (self.buf + chunk).split(b"\n")
        bars = [max(1, int(x)) for x in frames[-1].split(b";") if x.isdigit()] if frames else []
        if len(bars) < 2:
            return None
        self.pause, self.worked = 1, True
        if not self.stereo:
            bars = self.spread(bars)
            return bars, bars
        half = len(bars) // 2  # the left channel comes first, reversed: with the bass in the middle
        return self.spread(bars[half - 1 :: -1]), self.spread(bars[half:])

    def spread(self, bars):  # cava sends no more than 256 in all, however many it is asked for
        n = len(bars)
        return bars if n == self.bars else [bars[i * n // self.bars] for i in range(self.bars)]
