"""The music player on macOS: Spotify and Music, over Apple events (osascript, in its JavaScript flavour).

The rest of nowplaying speaks MPRIS, as on Linux; call() takes the same questions and answers them in the same
shape, so the code that picks songs and keeps the queue is one and the same on both systems.

Starting osascript takes a fifth of a second, so one copy stays running and answers a line at a time (about a
millisecond each). Only players that are already open are asked anything: nowplaying never starts one.
The first question makes macOS ask whether the terminal may control the player.
"""

import json
import os
import select
import subprocess
import threading
import time

PREFIX = "org.mpris.MediaPlayer2."  # the names Linux would use, so the rest needn't care
BUNDLES = {"spotify": "com.spotify.client", "music": "com.apple.Music"}
NAMES = {"spotify": "Spotify", "music": "Music"}
DENIED = -1743  # the user said no, or has not answered yet

SCRIPT = r"""
ObjC.import('Foundation');
ObjC.import('AppKit');
const IDS = %s;
const apps = {};
const app = (k) => apps[k] || (apps[k] = Application(IDS[k]));
const running = (k) =>
  Number($.NSRunningApplication.runningApplicationsWithBundleIdentifier(IDS[k]).count) > 0;
const STATE = {playing: 'Playing', paused: 'Paused', stopped: 'Stopped'};
const LOOPS = {off: 'None', one: 'Track', all: 'Playlist'};
const may = (f, d) => { try { const v = f(); return v === null || v === undefined ? d : v; } catch (e) { return d; } };

function spotify(a) {
  const s = a.properties();
  const p = {
    PlaybackStatus: STATE[s.playerState] || 'Stopped',
    Shuffle: !!s.shuffling,
    LoopStatus: s.repeating ? 'Playlist' : 'None',
    LoopModes: ['None', 'Playlist'],  // Spotify's dictionary has no 'repeat this song'
    Volume: (s.soundVolume || 0) / 100,
    Position: Math.round((s.playerPosition || 0) * 1e6),
    Metadata: {},
  };
  // each question takes Spotify about 15 ms: the rest of the song only when it is another song
  const t = a.currentTrack;
  const id = may(() => t.id(), '');
  if (id && id !== known.id) {
    known = {
      id: id,
      'mpris:trackid': '/com/spotify/' + id.split(':').slice(1).join('/'),
      'xesam:title': may(() => t.name(), ''),
      'xesam:artist': [may(() => t.artist(), '')].filter((x) => x),
      'xesam:album': may(() => t.album(), ''),
      'mpris:length': may(() => t.duration(), 0) * 1000,  // milliseconds, whatever the dictionary says
      'mpris:artUrl': may(() => t.artworkUrl(), ''),
    };
  }
  if (id) {
    p.Metadata = Object.assign({}, known);
    delete p.Metadata.id;
  }
  return p;
}
let known = {};

function music(a) {
  const state = may(() => a.playerState(), 'stopped');
  const p = {
    PlaybackStatus: STATE[state] || 'Playing',  // also 'fast forwarding' and 'rewinding'
    Shuffle: !!may(() => a.shuffleEnabled(), false),
    LoopStatus: LOOPS[may(() => a.songRepeat(), 'off')] || 'None',
    Volume: may(() => a.soundVolume(), 0) / 100,
    Position: Math.round(may(() => a.playerPosition(), 0) * 1e6),
    Metadata: {},
  };
  const t = a.currentTrack;
  const name = state === 'stopped' ? '' : may(() => t.name(), '');
  if (name) {
    p.Metadata = {
      'mpris:trackid': '/com/apple/Music/' + may(() => t.persistentID(), name),
      'xesam:title': name,
      'xesam:artist': [may(() => t.artist(), '')].filter((x) => x),
      'xesam:album': may(() => t.album(), ''),
      'mpris:length': Math.round(may(() => t.duration(), 0) * 1e6),
    };
  }
  return p;
}

// Spotify comes to the front whenever it is told to play something, however the event is sent (with or
// without 'may switch layer'): as it answers, and now and then again a moment later. So for a little while
// after each pick, whoever was in front (the terminal, as a rule) gets the front straight back. Heard as it
// happens: the run loop turns while the loop at the bottom waits for the next question.
const desk = $.NSWorkspace.sharedWorkspace;
const isSpotify = (a) => !a.isNil() && a.bundleIdentifier.js === IDS.spotify;
const GUARD = 1500;  // ms; it has come as late as 600
let guard = {until: 0};
desk.notificationCenter.addObserverForNameObjectQueueUsingBlock(
  'NSWorkspaceDidActivateApplicationNotification', $(), $.NSOperationQueue.mainQueue, (n) => {
    if (Date.now() < guard.until && isSpotify(n.userInfo.objectForKey('NSWorkspaceApplicationKey')))
      guard.app.activateWithOptions(0);
  });

const code = (s) => ((s.charCodeAt(0) << 24) | (s.charCodeAt(1) << 16) | (s.charCodeAt(2) << 8) | s.charCodeAt(3)) >>> 0;
function playTrack(uri, context) {
  const before = desk.frontmostApplication;
  // in Spotify already (the guard would have sent it back otherwise): stay there
  guard = before.isNil() || isSpotify(before)
    ? {until: 0}
    : {app: before, until: Date.now() + GUARD};
  send(uri, context);
}
function send(uri, context) {  // Spotify's 'play track', by hand, for the error numbers
  const to = $.NSAppleEventDescriptor.descriptorWithBundleIdentifier(IDS.spotify);
  const ev = $.NSAppleEventDescriptor.appleEventWithEventClassEventIDTargetDescriptorReturnIDTransactionID(
    code('spfy'), code('PCtx'), to, -1, 0);
  ev.setParamDescriptorForKeyword($.NSAppleEventDescriptor.descriptorWithString(uri), code('----'));
  if (context) ev.setParamDescriptorForKeyword($.NSAppleEventDescriptor.descriptorWithString(context), code('cotx'));
  const err = Ref();
  const reply = ev.sendEventWithOptionsTimeoutError(0x3 | 0x10, 10, err);  // wait for the answer; never interact
  if (reply.isNil()) throw Object.assign(new Error('play track failed'), {errorNumber: Number(err[0] && err[0].code) || 0});
  const failed = reply.paramDescriptorForKeyword(code('errn'));
  if (!failed.isNil() && failed.int32Value) throw Object.assign(new Error('play track refused'), {errorNumber: failed.int32Value});
}

function act(r) {
  if (r.op === 'list') return Object.keys(IDS).filter(running);
  if (!running(r.app)) throw Object.assign(new Error('not running'), {errorNumber: -600});
  const a = app(r.app), spot = r.app === 'spotify';
  switch (r.op) {
    case 'get': return spot ? spotify(a) : music(a);
    case 'PlayPause': a.playpause(); break;
    case 'Play': a.play(); break;
    case 'Pause': a.pause(); break;
    case 'Next': a.nextTrack(); break;
    case 'Previous': spot ? a.previousTrack() : a.backTrack(); break;
    case 'Seek': a.playerPosition = Math.max(0, a.playerPosition() + r.secs); break;
    case 'SetPosition': a.playerPosition = Math.max(0, r.secs); break;
    case 'OpenUri':
      if (!spot) throw new Error('only Spotify opens links');
      playTrack(r.uri, r.context);
      break;
    case 'Shuffle': if (spot) a.shuffling = r.value; else a.shuffleEnabled = r.value; break;
    case 'LoopStatus':
      if (spot) a.repeating = r.value !== 'None';
      else a.songRepeat = {None: 'off', Track: 'one', Playlist: 'all'}[r.value];
      break;
    case 'Volume': a.soundVolume = Math.round(r.value * 100); break;
    default: throw new Error('unknown question ' + r.op);
  }
  return true;
}

const input = $.NSFileHandle.fileHandleWithStandardInput;
const output = $.NSFileHandle.fileHandleWithStandardOutput;
let ready = false;
$.NSNotificationCenter.defaultCenter.addObserverForNameObjectQueueUsingBlock(
  'NSFileHandleDataAvailableNotification', input, $.NSOperationQueue.mainQueue, () => { ready = true; });
let buf = '';
for (;;) {
  ready = false;
  input.waitForDataInBackgroundAndNotify;
  while (!ready) $.NSRunLoop.currentRunLoop.runModeBeforeDate($.NSDefaultRunLoopMode, $.NSDate.dateWithTimeIntervalSinceNow(1));
  const data = input.availableData;
  if (!(Number(data.length) > 0)) break;  // nowplaying has gone
  buf += $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js;
  let i;
  while ((i = buf.indexOf('\n')) >= 0) {
    const line = buf.slice(0, i);
    buf = buf.slice(i + 1);
    let reply;
    try {
      reply = {ok: act(JSON.parse(line))};
    } catch (e) {
      reply = {error: String((e && e.message) || e), code: Number((e && e.errorNumber) || 0)};
    }
    output.writeData($(JSON.stringify(reply) + '\n').dataUsingEncoding($.NSUTF8StringEncoding));
  }
}
""" % json.dumps(BUNDLES)

# Tells nowplaying at once when a player changes song or pauses, or opens or quits; stops with nowplaying.
LISTEN = r"""
ObjC.import('Foundation');
ObjC.import('AppKit');
ObjC.import('unistd');
const output = $.NSFileHandle.fileHandleWithStandardOutput;
const parent = %d;
const say = function (n) { output.writeData($('\n').dataUsingEncoding($.NSUTF8StringEncoding)); };
const queue = $.NSOperationQueue.mainQueue;
const near = $.NSDistributedNotificationCenter.defaultCenter;
for (const name of %s) near.addObserverForNameObjectQueueUsingBlock(name, $(), queue, say);
const desk = $.NSWorkspace.sharedWorkspace.notificationCenter;
for (const name of ['NSWorkspaceDidLaunchApplicationNotification', 'NSWorkspaceDidTerminateApplicationNotification'])
  desk.addObserverForNameObjectQueueUsingBlock(name, $(), queue, say);
while (Number($.getppid()) === parent) {  // (ObjC.registerSubclass would hang on macOS 26: blocks instead)
  $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(1));
}
"""
SIGNALS = ["com.spotify.client.PlaybackStateChanged", "com.apple.Music.playerInfo"]


class Bridge:
    """One osascript that answers questions, a line of JSON each way."""

    LIFE = 3000  # questions before a fresh copy: osascript's bridge to Objective-C never gives memory back
    WAIT = 30  # seconds; long enough to answer macOS's question about control the first time

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.asked = 0
        self.buf = b""
        self.errors = {}  # player -> the error number of its last answer, while it fails

    def start(self):
        self.proc = subprocess.Popen(
            ["osascript", "-l", "JavaScript", "-e", SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.asked, self.buf = 0, b""

    def stop(self):
        p, self.proc = self.proc, None
        if p:
            try:
                p.kill()
                p.wait()
                p.stdin.close()
                p.stdout.close()
            except OSError:
                pass

    def line(self):  # the next line it writes, or None if it says nothing in time
        end = time.monotonic() + self.WAIT
        fd = self.proc.stdout.fileno()
        while b"\n" not in self.buf:
            left = end - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                return None
            chunk = os.read(fd, 65536)
            if not chunk:
                return None
            self.buf += chunk
        out, self.buf = self.buf.split(b"\n", 1)
        return out

    def ask(self, **q):  # -> the answer, or None
        with self.lock:
            for attempt in (0, 1):
                if not self.proc or self.proc.poll() is not None or self.asked >= self.LIFE:
                    self.stop()
                    try:
                        self.start()
                    except OSError:
                        return None
                self.asked += 1
                try:
                    self.proc.stdin.write(json.dumps(q).encode() + b"\n")
                except OSError:  # it had ended: once more with a new one
                    self.stop()
                    continue
                got = self.line()
                if got is None:  # stuck or gone: never send the same thing twice
                    self.stop()
                    return None
                try:
                    reply = json.loads(got)
                except ValueError:
                    self.stop()
                    return None
                if "error" in reply:
                    if q.get("app"):
                        self.errors[q["app"]] = reply.get("code")
                    return None
                self.errors.pop(q.get("app"), None)
                return reply["ok"]
            return None


bridge = Bridge()


def key(svc):
    k = (svc or "")[len(PREFIX) :] if (svc or "").startswith(PREFIX) else None
    return k if k in BUNDLES else None


def call(svc, iface, method, sig=None, *args, path=None):  # as the D-Bus one: a tuple, or None if it failed
    if method == "ListNames":
        got = bridge.ask(op="list")
        return None if got is None else ([PREFIX + k for k in got],)
    k = key(svc)
    if not k:
        return None
    if method == "GetAll":
        got = bridge.ask(op="get", app=k)
        return None if got is None else (got,)
    if method == "Set":
        q = dict(op=args[1], value=args[2].unpack())
    elif method == "Seek":
        q = dict(op="Seek", secs=args[0] / 1e6)
    elif method == "SetPosition":
        q = dict(op="SetPosition", secs=args[1] / 1e6)
    elif method == "OpenUri":
        uri, _, context = args[0].partition("?context=")
        q = dict(op="OpenUri", uri=uri, context=context or None)
    else:
        q = dict(op=method)
    return None if bridge.ask(app=k, **q) is None else ()


def listen(poke):  # runs for as long as nowplaying does; poke() on every change
    while True:
        try:
            p = subprocess.Popen(
                ["osascript", "-l", "JavaScript", "-e", LISTEN % (os.getpid(), json.dumps(SIGNALS))],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError:
            return  # the once-a-second look still works
        while p.stdout.read(1):
            poke()
        p.wait()
        time.sleep(5)


def problem():  # a hint for the screen when a player is open but can't be asked anything
    for k, code in list(bridge.errors.items()):
        if code == DENIED:
            where = "System Settings › Privacy & Security › Automation"
            return "let your terminal control %s: %s" % (NAMES[k], where)
    return None


def found():  # for --check: (name, version or None, what to do without it)
    return "osascript", "Apple events", ""
