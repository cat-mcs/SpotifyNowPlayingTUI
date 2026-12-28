"""The music player on Linux, and anywhere else with D-Bus: MPRIS, through PyGObject."""

try:
    import gi
    from gi.repository import Gio, GLib
except ImportError:
    gi = None

PREFIX, OBJ = "org.mpris.MediaPlayer2.", "/org/mpris/MediaPlayer2"
PLAYER, PROPS = "org.mpris.MediaPlayer2.Player", "org.freedesktop.DBus.Properties"
TYPES = {"Shuffle": "b", "LoopStatus": "s", "Volume": "d"}
ARGS = {"Seek": "(x)", "SetPosition": "(ox)", "OpenUri": "(s)"}
HINT = "sudo apt install python3-gi / sudo dnf install python3-gobject / sudo pacman -S python-gobject"


def call(service, path, iface, method, args=None):  # -> the answer as a tuple, or None if it failed
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        return bus.call_sync(service, path, iface, method, args, None, 0, 2000, None).unpack()
    except GLib.Error:
        return None


def players():
    bus = "org.freedesktop.DBus"
    got = gi and call(bus, "/org/freedesktop/DBus", bus, "ListNames")
    return [n[len(PREFIX) :] for n in got[0] if n.startswith(PREFIX)] if got else []


def props(name):
    got = call(PREFIX + name, OBJ, PROPS, "GetAll", GLib.Variant("(s)", (PLAYER,)))
    return got and got[0]


def put(name, prop, value):
    args = PLAYER, prop, GLib.Variant(TYPES[prop], value)
    call(PREFIX + name, OBJ, PROPS, "Set", GLib.Variant("(ssv)", args))


def do(name, method, *args):
    call(PREFIX + name, OBJ, PLAYER, method, GLib.Variant(ARGS[method], args) if args else None)


def listen(poke):
    if not gi:
        return
    context = GLib.MainContext.new()
    context.push_thread_default()
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)

    def changed(*_):
        poke()

    bus.signal_subscribe(None, None, None, OBJ, None, 0, changed)
    names = Gio.DBusSignalFlags.MATCH_ARG0_NAMESPACE  # players that come and go
    bus.signal_subscribe("org.freedesktop.DBus", None, "NameOwnerChanged", None, PREFIX[:-1], names, changed)
    GLib.MainLoop.new(context, False).run()


def problem():
    """What to tell the user when no player can be reached at all."""
    return None if gi else "install PyGObject: " + HINT


def found():  # for --check: (name, version or None, what to do without it)
    return "PyGObject", gi and gi.__version__, HINT
