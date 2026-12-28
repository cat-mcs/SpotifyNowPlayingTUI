"""Tests for nowplaying: python3 -m unittest
A fake player stands in for Spotify, so they never touch the music, and nothing here can reach the web.
"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request
from unittest.mock import Mock, patch

HOME = tempfile.mkdtemp(prefix="nowplaying-test-")  # for Spotify's files and ours, in place of your own
atexit.register(shutil.rmtree, HOME, ignore_errors=True)
os.environ.update(HOME=HOME, XDG_CACHE_HOME=HOME + "/.cache")
sys.dont_write_bytecode = True
urllib.request.urlopen = Mock(side_effect=OSError("no web in the tests"))


class FakeTime:
    """In place of the time module: sleeping takes no time."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, secs):
        self.now += secs


class Case(unittest.TestCase):
    def patch(self, thing, **values):  # until the end of the test
        for name, value in values.items():
            p = patch.object(thing, name, value)
            p.start()
            self.addCleanup(p.stop)


def tid(n):  # an id, of a song or anything else
    return str(n).rjust(22, "0")


# in place of background()
def at_once(job, *args):
    job(*args)


def never(job, *args):
    pass
