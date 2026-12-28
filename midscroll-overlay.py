#!/usr/bin/env python3
"""midscroll-overlay - session helper for midscroll's middle-drag autoscroll.

Two jobs, both over the daemon's socket at /run/midscroll/state.sock:

1. While a drag-scroll is active, draws the autoscroll cursor: a badge
   with a vertical-arrows icon locked to the point where midscroll has
   anchored the pointer, and a ghost cursor that follows your hand from
   there, the way Windows autoscroll looks (Wayland only; both are drawn
   with wlr-layer-shell).
2. Reports the focused window's class back to the daemon so it can pause
   itself over blacklisted apps (CAD, slicers, games that use middle-drag
   natively). Polled once a second via kdotool on Wayland KDE, or xprop
   on X11 - both tiny, ubiquitous tools, so no new library dependencies.

The drawing surface sits on the compositor's overlay layer with an empty
input region and no keyboard interactivity, so clicks, scrolling and focus
pass straight through it. It covers the monitor (the ghost has to be able
to go anywhere), so that empty input region is the thing that must never
be wrong: it is re-applied every time the surface is mapped, the surface
is only mapped while a drag is actually running, and it is taken down if
the daemon goes quiet for STALE_SEC or the socket drops.

The anchor position is read once per drag via kdotool (KWin scripting);
midscroll pins the real pointer for the whole drag, so one query is
enough, and the ghost's offsets come from the daemon. Without kdotool
nothing is drawn and scrolling is unaffected. On X11 sessions there is no
drawing, but focus reporting still runs.
"""

import array
import ctypes.util
import logging
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

log = logging.getLogger("midscroll-overlay")

WAYLAND = bool(os.environ.get("WAYLAND_DISPLAY"))

if WAYLAND:
    # gtk4-layer-shell must be loaded before libwayland-client, which a
    # Python process can only guarantee via LD_PRELOAD; re-exec once with
    # it set.
    _LS = ctypes.util.find_library("gtk4-layer-shell")
    if _LS and _LS not in os.environ.get("LD_PRELOAD", ""):
        os.environ["LD_PRELOAD"] = (_LS + " "
                                    + os.environ.get("LD_PRELOAD", "")).strip()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    import cairo
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gdk, Gio, GLib, Gtk
    from gi.repository import Gtk4LayerShell as LayerShell

SOCK_PATH = "/run/midscroll/state.sock"
ICON_PATH = "/usr/share/midscroll/move-vertical.svg"
BADGE_PX = 42       # badge diameter
ICON_PX = 24        # icon size inside the badge
GHOST_W = 22        # fallback cursor size, when the theme can't be read
GHOST_H = 34
GHOST_ALPHA = 1.0   # draw cursor copies fully opaque, like the real one
FOCUS_POLL_SEC = 1.0
STALE_SEC = 5.0     # take the overlay down if the daemon stops talking
MAX_OFFSET = 100000  # ignore an implausible position line

# Where to look for the pointer image, and what it might be called. The
# ghost is meant to be your cursor, so it is loaded from the same theme
# the compositor draws with rather than invented here.
CURSOR_DIRS = ("~/.local/share/icons", "~/.icons", "/usr/share/icons",
               "/usr/local/share/icons", "/usr/share/pixmaps")
CURSOR_NAMES = ("default", "left_ptr", "arrow", "top_left_arrow")
# Directional cursors Chromium shows during middle-click autoscroll
# (blink MiddleClickAutoscrollCursor / ui/base/cursor/cursor_factory.cc),
# each FreeDesktop name with a fallback for themes that lack it.
PAN_CURSOR_NAMES = {
    "all": ("all-scroll", "fleur"),
    "n": ("n-resize", "top_side"),
    "s": ("s-resize", "bottom_side"),
    "e": ("e-resize", "right_side"),
    "w": ("w-resize", "left_side"),
    "ne": ("ne-resize", "top_right_corner"),
    "nw": ("nw-resize", "top_left_corner"),
    "se": ("se-resize", "bottom_right_corner"),
    "sw": ("sw-resize", "bottom_left_corner"),
}
PAN_DEADZONE_PX = 15.0  # same per-axis dead zone as Chromium's autoscroll
PAN_DIAGONAL_RATIO = 0.5  # minor/major axis ratio needed for diagonal
DEFAULT_CURSOR_SIZE = 24
XCURSOR_IMAGE = 0xfffd0002  # chunk type for an image, in an Xcursor file
MAX_CURSOR_PX = 256         # sanity bound on an image we will map

FOCUS_TOOL = shutil.which("kdotool") if WAYLAND else shutil.which("xprop")

CSS = """
window { background: transparent; }
.badge {
    background-color: rgba(30, 30, 32, 0.82);
    border: 1px solid rgba(255, 255, 255, 0.28);
    border-radius: 9999px;
}
"""


def kde_input_setting(key, fallback=None):
    """A value from kcminputrc, where KDE keeps the cursor settings."""
    path = os.path.expanduser("~/.config/kcminputrc")
    try:
        with open(path) as f:
            for line in f:
                name, _, value = line.partition("=")
                if name.strip() == key and value.strip():
                    return value.strip()
    except OSError:
        pass
    return fallback


# Frozen on first use: while autoscroll runs, KWin's cursor theme is
# swapped to the blank one below, and our own cursor images must keep
# coming from the real theme.
_CURSOR_THEME = None


def cursor_theme_name():
    global _CURSOR_THEME
    if _CURSOR_THEME is None:
        _CURSOR_THEME = (os.environ.get("XCURSOR_THEME")
                         or kde_input_setting("cursorTheme", "default"))
    return _CURSOR_THEME


# A theme whose every cursor is a 1x1 transparent image; swapping KWin to
# it while the badge is on screen hides the real pointer underneath.
BLANK_THEME = "midscroll-blank"
THEME_STATE = os.path.expanduser(
    "~/.cache/midscroll/real-cursor-theme")


def _emit_cursor_changed():
    subprocess.run(["busctl", "--user", "emit", "/KGlobalSettings",
                    "org.kde.KGlobalSettings", "notifyChange", "ii", "5", "0"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def write_kwin_cursor_theme(name):
    subprocess.run(["kwriteconfig6", "--file", "kcminputrc",
                    "--group", "Mouse", "--key", "cursorTheme", name],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _emit_cursor_changed()


_x11_display = None


def x11_hide_cursor(hide):
    """Hide/show the X11 (XWayland) cursor, e.g. in Steam, via XFixes.

    KWin's cursor-theme swap only reaches Wayland cursor shapes; X11 apps
    like Steam are served by Xwayland, which draws its own cursor from the
    X11 cursor theme. XFixesHideCursor hides it until we show it again -
    the connection must stay open for as long as it is hidden.
    """
    global _x11_display
    try:
        import ctypes
        x11 = ctypes.CDLL("libX11.so.6")
        xf = ctypes.CDLL("libXfixes.so.3")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        for fn in (xf.XFixesHideCursor, xf.XFixesShowCursor):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        if hide:
            if _x11_display is None:
                if not os.environ.get("DISPLAY"):
                    return
                _x11_display = x11.XOpenDisplay(None)
            if not _x11_display:
                _x11_display = None
                return
            root = x11.XDefaultRootWindow(_x11_display)
            xf.XFixesHideCursor(_x11_display, root)
            x11.XFlush(_x11_display)
        elif _x11_display is not None:
            root = x11.XDefaultRootWindow(_x11_display)
            xf.XFixesShowCursor(_x11_display, root)
            x11.XFlush(_x11_display)
            x11.XCloseDisplay(_x11_display)
            _x11_display = None
    except Exception:
        log.debug("X11 cursor hide/show failed", exc_info=True)


def recover_leaked_blank_theme():
    """Put the user's cursor theme back after a crashed session."""
    if kde_input_setting("cursorTheme") != BLANK_THEME:
        return
    try:
        with open(THEME_STATE) as f:
            real = f.read().strip()
    except OSError:
        real = "breeze_cursors"
    write_kwin_cursor_theme(real or "breeze_cursors")
    try:
        os.unlink(THEME_STATE)
    except OSError:
        pass


def cursor_size():
    for value in (os.environ.get("XCURSOR_SIZE"),
                  kde_input_setting("cursorSize")):
        try:
            size = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < size <= MAX_CURSOR_PX:
            return size
    return DEFAULT_CURSOR_SIZE


def pan_cursor_kind(dx, dy):
    """Directional cursor key for a drag offset (Chromium-style).

    Diagonal arrows only when the minor axis is a fair fraction of the
    major one: almost all scrolling is straight up/down or left/right.
    """
    ax, ay = abs(dx), abs(dy)
    big, small = (ax, ay) if ax >= ay else (ay, ax)
    if big <= PAN_DEADZONE_PX:
        return "all"
    if small < PAN_DIAGONAL_RATIO * big:
        if ay >= ax:
            return "n" if dy < 0 else "s"
        return "w" if dx < 0 else "e"
    return ("n" if dy < 0 else "s") + ("w" if dx < 0 else "e")


def find_cursor_file(theme, names=CURSOR_NAMES, seen=None):
    """Path to a cursor by name list, following Inherits= if needed."""
    seen = seen if seen is not None else set()
    if not theme or theme in seen or len(seen) > 8:
        return None
    seen.add(theme)
    inherits = []
    for directory in CURSOR_DIRS:
        base = os.path.join(os.path.expanduser(directory), theme)
        for name in names:
            path = os.path.join(base, "cursors", name)
            if os.path.isfile(path):
                return path
        try:
            with open(os.path.join(base, "index.theme")) as f:
                for line in f:
                    if line.startswith("Inherits"):
                        inherits += [p.strip() for p in
                                     line.partition("=")[2].split(",")
                                     if p.strip()]
        except OSError:
            pass
    for parent in inherits:
        path = find_cursor_file(parent, names, seen)
        if path:
            return path
    return None


def read_xcursor(path, want):
    """(pixels, width, height, xhot, yhot) for one image in an Xcursor file.

    Xcursor is a small container: a header, a table of contents, then
    chunks. We take the image chunk whose nominal size is closest to the
    one the compositor would have picked, and the first frame if the
    cursor happens to be animated. Only sizes we would actually draw are
    accepted, so a corrupt or hostile file can't make us map something
    enormous.
    """
    try:
        with open(path, "rb") as f:
            data = f.read(4 << 20)
    except OSError:
        return None
    if len(data) < 16 or data[:4] != b"Xcur":
        return None
    _magic, header, _version, ntoc = struct.unpack_from("<4sIII", data)
    best = None
    for i in range(min(ntoc, 1024)):
        try:
            ctype, nominal, pos = struct.unpack_from("<III", data,
                                                     header + i * 12)
        except struct.error:
            break
        if ctype != XCURSOR_IMAGE:
            continue
        if best is None or abs(nominal - want) < abs(best[0] - want):
            best = (nominal, pos)
    if best is None:
        return None
    try:
        (_size, _type, _subtype, _version, width, height, xhot, yhot,
         _delay) = struct.unpack_from("<9I", data, best[1])
    except struct.error:
        return None
    if not (0 < width <= MAX_CURSOR_PX and 0 < height <= MAX_CURSOR_PX):
        return None
    if not (xhot <= width and yhot <= height):
        return None
    off = best[1] + 36
    count = width * height
    try:
        pixels = struct.unpack_from(f"<{count}I", data, off)
    except struct.error:
        return None
    # Xcursor stores premultiplied ARGB little-endian, which is what a
    # cairo ARGB32 surface wants once it is in this machine's word order.
    return array.array("I", pixels).tobytes(), width, height, xhot, yhot


def active_window_class():
    """Class of the focused window, or "" if it can't be determined."""
    try:
        if WAYLAND:
            # KDE only: kdotool drives KWin's scripting API.
            out = subprocess.run(
                ["kdotool", "getactivewindow", "getwindowclassname"],
                capture_output=True, text=True, timeout=5)
            return out.stdout.strip() if out.returncode == 0 else ""
        out = subprocess.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"],
                             capture_output=True, text=True, timeout=5)
        m = re.search(r"window id # (0x[0-9a-fA-F]+)", out.stdout)
        if not m:
            return ""
        out = subprocess.run(["xprop", "-id", m.group(1), "WM_CLASS"],
                             capture_output=True, text=True, timeout=5)
        # WM_CLASS(STRING) = "instance", "Class"; report both so the
        # daemon's substring match sees whichever casing the app uses.
        m = re.search(r'=\s*"([^"]*)",\s*"([^"]*)"', out.stdout)
        return f"{m.group(1)} {m.group(2)}" if m else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def monitor_bounds():
    """Bounding box of all monitors, or None if the display is unknown."""
    monitors = Gdk.Display.get_default().get_monitors()
    rects = []
    for i in range(monitors.get_n_items()):
        geo = monitors.get_item(i).get_geometry()
        rects.append((geo.x, geo.y, geo.x + geo.width, geo.y + geo.height))
    if not rects:
        return None
    return (min(r[0] for r in rects), min(r[1] for r in rects),
            max(r[2] for r in rects), max(r[3] for r in rects))


def report_bounds(sock, stop):
    """Push the monitor bounding box to the daemon until it dies.

    The daemon runs as root and cannot query the KDE session itself, so
    the overlay (which can) reports the desktop bounds for the drag
    clamp. Sent on connect and whenever the layout changes.
    """
    last = None
    while not stop.is_set():
        bounds = monitor_bounds()
        if bounds is not None and bounds != last:
            last = bounds
            log.info("reporting monitor bounds: %s", bounds)
            try:
                sock.sendall(("bounds %d %d %d %d\n" % bounds).encode())
            except OSError:
                return
        stop.wait(5)


def report_anchor(sock, stop, overlay):
    """Push the anchor position to the daemon whenever it is set.

    The daemon runs as root and cannot query the pointer position
    itself (kdotool fails without a session), so the overlay reports
    the anchor it found for the drag clamp.
    """
    last = None
    while not stop.is_set():
        anchor = overlay.anchor if overlay is not None else None
        if anchor is not None and anchor != last:
            last = anchor
            try:
                sock.sendall(("anchor %d %d\n" % anchor).encode())
            except OSError:
                return
        stop.wait(0.1)


def report_focus(sock, stop):
    """Push focus changes to the daemon until the connection dies."""
    if not FOCUS_TOOL:
        log.warning("%s not found; app blacklist will be inactive",
                    "kdotool" if WAYLAND else "xprop")
        return
    last = None
    while not stop.is_set():
        cls = active_window_class()
        if cls != last:
            last = cls
            try:
                sock.sendall(b"focus " + cls.encode("utf-8", "replace")
                             + b"\n")
            except OSError:
                return
        stop.wait(FOCUS_POLL_SEC)


if WAYLAND:
    def load_cursor(names):
        """(surface, xhot, yhot) for the first matching name in the theme.

        Read straight out of the active Xcursor theme - the same file the
        compositor draws from - so the overlay shows the real cursor icon
        the user picked, not a drawing of it.
        """
        path = find_cursor_file(cursor_theme_name(), names)
        if not path:
            return None
        image = read_xcursor(path, cursor_size())
        if not image:
            log.warning("could not read cursor %s", path)
            return None
        pixels, width, height, xhot, yhot = image
        stride = cairo.ImageSurface.format_stride_for_width(
            cairo.FORMAT_ARGB32, width)
        surface = cairo.ImageSurface.create_for_data(
            bytearray(pixels), cairo.FORMAT_ARGB32, width, height, stride)
        log.info("cursor %s: %s (%dx%d, hotspot %d,%d)",
                 names[0], path, width, height, xhot, yhot)
        return surface, xhot, yhot

    def draw_fallback_ghost(cr, width, height):
        """A plain arrow, for when the theme can't be read."""
        s = min(width / GHOST_W, height / GHOST_H)
        cr.scale(s, s)
        cr.move_to(1, 1)
        cr.line_to(1, 25)
        cr.line_to(6.5, 20)
        cr.line_to(10, 28.5)
        cr.line_to(13.5, 27)
        cr.line_to(10, 19)
        cr.line_to(17, 18.5)
        cr.close_path()
        cr.set_source_rgba(1, 1, 1, 1.0)
        cr.fill_preserve()
        cr.set_source_rgba(0, 0, 0, 1.0)
        cr.set_line_width(1.5)
        cr.stroke()

    def make_cursor_drawer(cursor, alpha=1.0, fallback=False):
        """Draw function for a theme cursor image (or a plain arrow)."""
        def draw(_area, cr, width, height, *_data):
            if cursor is None:
                if fallback:
                    draw_fallback_ghost(cr, width, height)
                return
            cr.set_source_surface(cursor[0], 0, 0)
            if alpha < 1.0:
                cr.paint_with_alpha(alpha)
            else:
                cr.paint()
        return draw


    class Overlay:
        """The badge and ghost cursor, on two click-through surfaces.

        The badge lives on its own layer-shell surface bound to the
        anchor's monitor, and the ghost on a second surface bound to the
        ghost's monitor. A single surface can only sit on one monitor, so
        keeping both on one surface made the badge vanish whenever the
        ghost crossed to another monitor - the anchor must stay put.
        """

        def _make_window(self):
            win = Gtk.Window(application=self.app)
            LayerShell.init_for_window(win)
            LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
            LayerShell.set_namespace(win, "midscroll")
            LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.NONE)
            LayerShell.set_exclusive_zone(win, -1)
            # All four edges: the surface covers the monitor, so the
            # drawing can be placed anywhere on it. Nothing on it takes
            # input.
            for edge in (LayerShell.Edge.TOP, LayerShell.Edge.BOTTOM,
                         LayerShell.Edge.LEFT, LayerShell.Edge.RIGHT):
                LayerShell.set_anchor(win, edge, True)
            # The surface is recreated whenever the window is shown again,
            # and a full-screen surface that took input would swallow every
            # click in the session, so this is re-applied on every map -
            # never assumed to have survived from last time.
            win.connect("realize", self._make_click_through)
            win.connect("map", self._make_click_through)
            return win

        def __init__(self, app):
            self.app = app
            self.badge_win = self._make_window()
            self.ghost_win = self._make_window()
            self.badge = Gtk.DrawingArea()
            self.ghost = Gtk.DrawingArea()
            self.cursors = {}
            self.cursor_signature = None
            self.cursor_hidden = False
            self.badge_kind = "all"
            self.ghost_kind = "all"
            self.badge_hotspot = (BADGE_PX // 2, BADGE_PX // 2)
            self.ghost_hotspot = (0, 0)
            self.ghost_visible = True
            self.badge_fixed = Gtk.Fixed()
            self.badge_fixed.put(self.badge, 0, 0)
            self.badge_win.set_child(self.badge_fixed)
            self.ghost_fixed = Gtk.Fixed()
            self.ghost_fixed.put(self.ghost, 0, 0)
            self.ghost_win.set_child(self.ghost_fixed)

            css = Gtk.CssProvider()
            css.load_from_string(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), css,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

            self.active = False
            self.seq = 0        # discards stale position queries
            self.anchor = None  # global anchor position
            self.offset = (0, 0)
            self.badge_geo = None  # geometry of the anchor's monitor
            self.ghost_geo = None  # geometry of the ghost's monitor
            self.last_line = time.monotonic()
            GLib.timeout_add_seconds(1, self._check_stale)
            self._refresh_cursor()

        def _cursor_signature(self):
            theme = cursor_theme_name()
            path = find_cursor_file(theme)
            try:
                stat_result = os.stat(path) if path else None
            except OSError:
                stat_result = None
            return (theme, cursor_size(), path,
                    stat_result.st_mtime_ns if stat_result else None,
                    stat_result.st_size if stat_result else None)

        def _cursor_for(self, kind):
            if kind not in self.cursors:
                self.cursors[kind] = load_cursor(PAN_CURSOR_NAMES[kind])
            return self.cursors[kind]

        def _apply_kind(self, area, kind, alpha, fallback):
            cursor = self._cursor_for(kind)
            if cursor is None:
                if fallback:
                    size, hotspot = (GHOST_W, GHOST_H), (1, 1)
                else:
                    size = (BADGE_PX, BADGE_PX)
                    hotspot = (BADGE_PX // 2, BADGE_PX // 2)
                area.set_size_request(*size)
            else:
                hotspot = (cursor[1], cursor[2])
                area.set_size_request(cursor[0].get_width(),
                                      cursor[0].get_height())
            area.set_draw_func(make_cursor_drawer(cursor, alpha, fallback))
            return hotspot

        def _apply_badge(self):
            self.badge_hotspot = self._apply_kind(self.badge, self.badge_kind,
                                                  1.0, False)

        def _apply_ghost(self):
            self.ghost_hotspot = self._apply_kind(self.ghost, self.ghost_kind,
                                                  GHOST_ALPHA, True)

        def _refresh_cursor(self):
            """Reload cursors when the compositor's cursor settings change."""
            signature = self._cursor_signature()
            if signature == self.cursor_signature:
                return
            self.cursor_signature = signature
            self.cursors = {}
            self._apply_badge()
            self._apply_ghost()

        def _make_click_through(self, win, *_):
            surface = win.get_surface()
            if surface is not None:
                surface.set_input_region(cairo.Region())

        def _check_stale(self):
            """Watchdog for the two ways this could go wrong.

            Never leave the overlay up if the daemon stops talking, and
            re-assert the empty input region while it is up, so even a
            missed map signal can only cost a fraction of a second of
            clicks rather than the rest of the session.
            """
            if self.active:
                self._make_click_through(self.badge_win)
                self._make_click_through(self.ghost_win)
                self._refresh_cursor()
                if time.monotonic() - self.last_line > STALE_SEC:
                    log.warning("no state from midscroll for %.0fs; hiding",
                                STALE_SEC)
                    self.set_active(False)
            return True

        def note_line(self):
            self.last_line = time.monotonic()

        def _hide_real_cursor(self):
            """Swap KWin to the blank cursor theme while the badge is up."""
            if self.cursor_hidden:
                return
            try:
                os.makedirs(os.path.dirname(THEME_STATE), exist_ok=True)
                with open(THEME_STATE, "w") as f:
                    f.write(cursor_theme_name() + "\n")
                write_kwin_cursor_theme(BLANK_THEME)
                self.cursor_hidden = True
            except OSError:
                log.warning("could not hide the real cursor")
                return
            x11_hide_cursor(True)

        def _show_real_cursor(self):
            if not self.cursor_hidden:
                return
            write_kwin_cursor_theme(cursor_theme_name())
            try:
                os.unlink(THEME_STATE)
            except OSError:
                pass
            self.cursor_hidden = False
            x11_hide_cursor(False)

        def set_active(self, active):
            self.note_line()
            if active == self.active:
                return
            self.active = active
            self.seq += 1
            if active:
                self._hide_real_cursor()
            else:
                self._show_real_cursor()
            if not active:
                self.badge_win.set_visible(False)
                self.ghost_win.set_visible(False)
                self.anchor = None
                self.offset = (0, 0)
                self.ghost_kind = "all"
                return
            self._refresh_cursor()
            # The pointer is pinned for the whole drag, so one query does.
            try:
                proc = Gio.Subprocess.new(
                    ["kdotool", "getmouselocation", "--shell"],
                    Gio.SubprocessFlags.STDOUT_PIPE
                    | Gio.SubprocessFlags.STDERR_SILENCE)
            except GLib.Error:
                log.warning("kdotool not available; nothing will be drawn")
                return
            proc.communicate_utf8_async(None, None, self._got_pos, self.seq)

        def set_offset(self, dx, dy):
            """Where the ghost is, relative to the anchor."""
            self.note_line()
            self.offset = (dx, dy)
            kind = pan_cursor_kind(dx, dy)
            if kind != self.ghost_kind:
                self.ghost_kind = kind
                self._apply_ghost()
            if self.active and self.anchor is not None:
                self._layout()

        def set_ghost_visible(self, visible):
            self.ghost_visible = visible
            self.ghost.set_visible(visible)

        def _got_pos(self, proc, res, seq):
            try:
                _ok, out, _err = proc.communicate_utf8_finish(res)
            except GLib.Error:
                return
            if seq != self.seq or not self.active:
                return  # the drag already ended
            mx = re.search(r"x[=:](-?\d+)", out, re.I)
            my = re.search(r"y[=:](-?\d+)", out, re.I)
            if not (mx and my):
                log.warning("bad kdotool output: %r", out)
                return
            self._anchor_at(int(mx.group(1)), int(my.group(1)))
            self._layout()
            self.badge_win.set_visible(True)
            self.ghost_win.set_visible(True)
            self._make_click_through(self.badge_win)
            self._make_click_through(self.ghost_win)

        def _anchor_at(self, x, y):
            self.anchor = (x, y)
            self._select_badge_monitor(x, y)

        def _monitor_for(self, x, y):
            """The monitor containing a global coordinate, or None."""
            monitors = Gdk.Display.get_default().get_monitors()
            for i in range(monitors.get_n_items()):
                mon = monitors.get_item(i)
                geo = mon.get_geometry()
                if (geo.x <= x < geo.x + geo.width
                        and geo.y <= y < geo.y + geo.height):
                    return mon
            return None

        def _select_badge_monitor(self, x, y):
            """Bind the badge surface to the anchor's monitor, once."""
            mon = self._monitor_for(x, y)
            self.badge_geo = None
            if mon is not None:
                LayerShell.set_monitor(self.badge_win, mon)
                self.badge_geo = mon.get_geometry()

        def _select_ghost_monitor(self, x, y):
            """Bind the ghost surface to the monitor holding the ghost."""
            mon = self._monitor_for(x, y)
            self.ghost_geo = None
            if mon is not None:
                LayerShell.set_monitor(self.ghost_win, mon)
                self.ghost_geo = mon.get_geometry()

        def _layout(self):
            if self.anchor is None:
                return
            ax, ay = self.anchor
            gx, gy = ax + self.offset[0], ay + self.offset[1]
            # The badge never moves: it stays on the anchor's monitor, so
            # it is drawn whenever the anchor is on a known monitor.
            if self.badge_geo is not None:
                self.badge.set_visible(True)
                self.badge_fixed.move(
                    self.badge,
                    ax - self.badge_geo.x - self.badge_hotspot[0],
                    ay - self.badge_geo.y - self.badge_hotspot[1])
            else:
                self.badge.set_visible(False)
            # The ghost follows the hand onto its own monitor. In the gap
            # between monitors there is nowhere to draw, so hide it and
            # keep the last surface instead of falling back to absolute
            # coordinates (meaningless for a monitor-bound surface).
            if self._monitor_for(gx, gy) is None:
                self.ghost.set_visible(False)
                return
            self._select_ghost_monitor(gx, gy)
            if self.ghost_geo is not None:
                self.ghost.set_visible(self.ghost_visible)
                self.ghost_fixed.move(
                    self.ghost,
                    gx - self.ghost_geo.x - self.ghost_hotspot[0],
                    gy - self.ghost_geo.y - self.ghost_hotspot[1])


def overflow_uid():
    """The uid the kernel shows for an owner outside our user namespace."""
    try:
        with open("/proc/sys/kernel/overflowuid") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 65534


def socket_is_trustworthy(path=SOCK_PATH):
    """True if the state socket is the daemon's, not one someone planted.

    /run/midscroll is root-owned, so a socket there being anything else
    means something is badly wrong - which is exactly when it is worth
    not connecting, and worth not reporting our focused window to.

    The owner test has to allow for this being a sandboxed *user*
    service: systemd puts one in a user namespace where our own uid is
    the only one mapped, so root - like every other owner - reads back as
    the overflow uid. Root or an owner we cannot name is as good as it
    gets from in here; an owner we *can* name (ourselves, another logged
    in user) is precisely the case worth refusing.
    """
    try:
        st = os.stat(path)
    except OSError:
        return False
    return (stat.S_ISSOCK(st.st_mode)
            and st.st_uid in (0, overflow_uid()))


def handle_line(overlay, text):
    """One line from the daemon: "1", "0" or "pos <dx> <dy>"."""
    if text == "1":
        overlay.set_active(True)
    elif text == "0":
        overlay.set_active(False)
    elif text.startswith("pos "):
        parts = text.split()
        if len(parts) != 3:
            return
        try:
            dx, dy = int(parts[1]), int(parts[2])
        except ValueError:
            return
        if abs(dx) <= MAX_OFFSET and abs(dy) <= MAX_OFFSET:
            overlay.set_offset(dx, dy)
    elif text.startswith("ghost "):
        overlay.set_ghost_visible(text == "ghost 1")


def watch_socket(overlay):
    """Follow the daemon's state socket, reconnecting if it goes away.

    Each connection also gets a thread pushing focus reports back up it.
    """
    complained = False
    while True:
        stop = threading.Event()
        try:
            if not socket_is_trustworthy():
                if not complained:
                    complained = True
                    log.warning("%s is not a root-owned socket; not "
                                "connecting", SOCK_PATH)
                raise OSError
            complained = False
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.connect(SOCK_PATH)
                threading.Thread(target=report_focus, args=(s, stop),
                                 daemon=True).start()
                threading.Thread(target=report_bounds, args=(s, stop),
                                 daemon=True).start()
                threading.Thread(target=report_anchor,
                                 args=(s, stop, overlay),
                                 daemon=True).start()
                for line in s.makefile("r"):
                    if overlay:
                        GLib.idle_add(handle_line, overlay, line.strip())
        except OSError:
            pass
        finally:
            stop.set()
        if overlay:
            GLib.idle_add(overlay.set_active, False)
        time.sleep(2)


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s: %(message)s")
    if not WAYLAND:
        # X11 has no supported click-through overlay implementation here.
        # Keep focus reporting, but do not claim that ghost mode is active.
        log.info("X11 session: ghost cursor and badge unavailable; "
                 "focus reporting only")
        watch_socket(None)
        return

    recover_leaked_blank_theme()
    app = Gtk.Application(application_id="org.midscroll.overlay",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(app):
        overlay = Overlay(app)
        threading.Thread(target=watch_socket, args=(overlay,),
                         daemon=True).start()

    app.connect("activate", activate)
    app.hold()  # stay alive while the badge is hidden
    try:
        app.run()
    finally:
        recover_leaked_blank_theme()


if __name__ == "__main__":
    main()
