"""The music player on Linux (and anywhere else with D-Bus): MPRIS, through PyGObject.

PyGObject is only imported when the player is first asked something, so that the rest of nowplaying, --check and
the tests work without it.
"""

GI = None  # (Gio, GLib), or False if PyGObject is missing
OBJ = "/org/mpris/MediaPlayer2"

HINT = (
    "install PyGObject: sudo apt install python3-gi / sudo dnf install python3-gobject / "
    "sudo pacman -S python-gobject"
)


def gi():
    global GI
    if GI is None:
        try:
            from gi.repository import Gio, GLib

            GI = Gio, GLib
        except (ImportError, ValueError):
            GI = False
    return GI


def call(svc, iface, method, sig=None, *args, path=OBJ):  # the answer as a tuple, or None if it failed
    g = gi()
    if not g:
        return None
    Gio, GLib = g
    args = tuple(GLib.Variant(a.sig, a.v) if hasattr(a, "sig") else a for a in args)
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        return bus.call_sync(
            svc, path, iface, method, GLib.Variant(sig, args) if sig else None, None, 0, 2000, None
        ).unpack()
    except GLib.Error:
        return None


def listen(poke):  # the player announces changes: look at once instead of within a second
    g = gi()
    if not g:
        return
    Gio, GLib = g
    ctx = GLib.MainContext.new()
    ctx.push_thread_default()
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    except GLib.Error:
        return  # the once-a-second look still works

    def changed(*_):
        poke()

    bus.signal_subscribe(None, None, None, OBJ, None, 0, changed)
    bus.signal_subscribe(
        "org.freedesktop.DBus",
        None,
        "NameOwnerChanged",
        None,
        "org.mpris.MediaPlayer2",
        Gio.DBusSignalFlags.MATCH_ARG0_NAMESPACE,
        changed,
    )
    GLib.MainLoop.new(ctx, False).run()


def problem():  # a hint for the screen when no player can be reached at all
    return None if gi() else HINT


def found():  # for --check: (name, version or None, what to do without it)
    if not gi():
        return "PyGObject", None, HINT[len("install PyGObject: ") :]
    import gi as pygobject

    return "PyGObject", getattr(pygobject, "__version__", "") or "found", ""
