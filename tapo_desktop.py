"""
Tapo Desktop - a tiny native GUI for TP-Link Tapo devices (plugs, bulbs, strips).

Features
  - Discover devices on the LAN, or add one by IP; devices are remembered
  - On/off, brightness, color temperature, color, live energy readout
  - Runs in the system tray (the X button hides the window instead of quitting)
  - Single instance: launching it again just brings up the running window
  - Global keyboard shortcuts: toggle / on / off / apply a lighting profile
  - Optional "Start with Windows" (starts hidden in the tray)
  - Password kept in Windows Credential Manager, never in the JSON config

Dev install:  pip install python-kasa keyring pystray pillow
Run:          python tapo_desktop.py          (add --background to start hidden)
"""
import asyncio
import base64
import colorsys
import io
import ipaddress
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from tkinter import colorchooser, filedialog, messagebox, ttk
from tkinter import font as tkfont

from kasa import Credentials, Discover, Module

try:
    import keyring
except ImportError:
    keyring = None

try:
    import pystray
    from PIL import Image, ImageDraw
except ImportError:
    pystray = None
    Image = ImageDraw = None

IS_WIN = sys.platform == "win32"
if IS_WIN:
    import ctypes
    import winreg
    from ctypes import wintypes

__version__ = "1.4.0"
APP = "TapoDesktop"
REFRESH_MS = 5000
CARD_MIN_W = 440          # narrowest a card may get in grid view (96-dpi pixels, scaled by px())
DEFAULT_SETTINGS = {"close_to_tray": True, "notify": True, "shortcuts_enabled": True,
                    "theme": "system", "ui_scale": 100, "card_view": "list"}
ACTION_LABELS = {"Toggle": "toggle", "Turn on": "on", "Turn off": "off", "Apply profile": "profile",
                 "Brightness up": "bri_up", "Brightness down": "bri_down"}
BRIGHTNESS_ACTIONS = ("bri_up", "bri_down")
LOST_AFTER = 3                        # failed refreshes (~15 s) before a device counts as lost
RELOCATE_MIN_WAIT, RELOCATE_MAX_WAIT = 90, 900   # seconds between searches for lost devices


# ---------------------------------------------------------------- config ----
def config_path():
    base = os.getenv("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    folder = os.path.join(base, APP)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "config.json")


def load_config():
    try:
        with open(config_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def get_password(user):
    if keyring and user:
        try:
            return keyring.get_password(APP, user) or ""
        except Exception:  # noqa: BLE001
            return ""
    return ""


def set_password(user, pw):
    if keyring and user:
        try:
            keyring.set_password(APP, user, pw)
        except Exception:  # noqa: BLE001
            pass


def delete_password(user):
    if keyring and user:
        try:
            keyring.delete_password(APP, user)
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------- start with Windows ----
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.exists(pyw) else sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}" --background'


def get_autostart():
    if not IS_WIN:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
            return True
    except OSError:
        return False


def set_autostart(on):
    if not IS_WIN:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, APP)
                except OSError:
                    pass
    except OSError:
        pass


# ------------------------------------------------------------- Win32 plumbing ----
WM_HOTKEY, WM_APP, WM_QUIT = 0x0312, 0x8000, 0x0012
MOD_NOREPEAT = 0x4000
ERROR_ALREADY_EXISTS, ERROR_HOTKEY_ALREADY_REGISTERED = 183, 1409

if IS_WIN:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                    wintypes.UINT, wintypes.UINT, wintypes.UINT]
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short


class SingleInstance:
    """Named mutex = 'am I the first copy?'; named event = 'please show your window'."""

    def __init__(self):
        self.already = False
        self.mutex = self.event = None
        if not IS_WIN:
            return
        self.mutex = kernel32.CreateMutexW(None, False, "Local\\TapoDesktop.Mutex")
        self.already = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        self.event = kernel32.CreateEventW(None, False, False, "Local\\TapoDesktop.Show")

    def notify_existing(self):
        if self.event:
            kernel32.SetEvent(self.event)

    def wait(self, ms):
        return bool(self.event) and kernel32.WaitForSingleObject(self.event, ms) == 0


class HotkeyManager:
    """RegisterHotKey must be called from the thread that receives WM_HOTKEY, so one
    dedicated thread owns all hotkeys and runs a message loop. Other threads hand it
    work through `call()`."""

    def __init__(self, on_trigger):
        self.on_trigger = on_trigger
        self.cmds = queue.Queue()
        self.thread_id = None
        self.ready = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()
        self.ready.wait(3)

    def _loop(self):
        self.thread_id = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # creates this thread's queue
        self.ready.set()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r in (0, -1):
                break
            if msg.message == WM_HOTKEY:
                self.on_trigger(int(msg.wParam))
            elif msg.message == WM_APP:
                self._drain()

    def _drain(self):
        while True:
            try:
                fn, box = self.cmds.get_nowait()
            except queue.Empty:
                return
            try:
                box["result"] = fn()
            except Exception as e:  # noqa: BLE001
                box["error"] = e
            box["event"].set()

    def call(self, fn, timeout=3):
        box = {"event": threading.Event()}
        self.cmds.put((fn, box))
        user32.PostThreadMessageW(self.thread_id, WM_APP, 0, 0)
        if not box["event"].wait(timeout):
            return None, TimeoutError("hotkey thread did not answer")
        return box.get("result"), box.get("error")

    def register(self, hid, mods, vk, repeat=False):
        """Returns None on success, otherwise a short error string."""
        def reg():
            if user32.RegisterHotKey(None, hid, mods | (0 if repeat else MOD_NOREPEAT), vk):
                return None
            code = ctypes.get_last_error()
            return "key in use" if code == ERROR_HOTKEY_ALREADY_REGISTERED else f"error {code}"
        res, err = self.call(reg)
        return str(err) if err else res

    def unregister(self, hid):
        self.call(lambda: user32.UnregisterHotKey(None, hid))

    def stop(self):
        if self.thread_id:
            user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)


MODIFIER_KEYSYMS = {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
                    "Win_L", "Win_R", "Meta_L", "Meta_R", "Caps_Lock", "Num_Lock", "Super_L", "Super_R"}


def current_modifiers():
    """Modifier keys physically held right now -> (bitmask for RegisterHotKey, names)."""
    mods, names = 0, []
    for vk, bit, name in ((0x11, 2, "Ctrl"), (0x12, 1, "Alt"), (0x10, 4, "Shift"),
                          (0x5B, 8, "Win"), (0x5C, 8, "Win")):
        if user32.GetAsyncKeyState(vk) & 0x8000 and not mods & bit:
            mods |= bit
            names.append(name)
    return mods, names


# ------------------------------------------------------------ theme + window ----
PALETTES = {
    "light": dict(bg="#f3f3f3", fg="#1a1a1a", field="#ffffff", btn="#e3e3e3", sel="#cfe3f7",
                  border="#c4c4c4", accent="#0a64c8", mute="#6b6b6b", warn="#a05a00",
                  ok="#1a8a3a", bad="#c0392b"),
    "dark": dict(bg="#202124", fg="#e8eaed", field="#2b2d31", btn="#35383d", sel="#3d4f66",
                 border="#454950", accent="#6aaeff", mute="#9aa0a6", warn="#e8b04a",
                 ok="#4cd37b", bad="#ff7b7b"),
}


def system_theme():
    """'dark' or 'light' according to the Windows app-mode setting."""
    if IS_WIN:
        try:
            key = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                return "light" if winreg.QueryValueEx(k, "AppsUseLightTheme")[0] else "dark"
        except OSError:
            pass
    return "light"


def set_dark_titlebar(win, dark):
    """Make the native title bar dark/light (Windows 10 1809+ / 11)."""
    if not IS_WIN:
        return
    try:
        win.update_idletasks()
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        dwm = ctypes.WinDLL("dwmapi")
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):   # 20 = current, 19 = pre-20H1 builds
            if dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), attr, ctypes.byref(val), 4) == 0:
                break
    except Exception:  # noqa: BLE001
        pass


def parse_geometry(g):
    """'620x780+100+-8' -> (620, 780, 100, -8); None if it doesn't parse."""
    m = re.match(r"(\d+)x(\d+)([+-])(-?\d+)([+-])(-?\d+)", g)
    if not m:
        return None
    x = int(m[4]) if m[3] == "+" else -int(m[4])
    y = int(m[6]) if m[5] == "+" else -int(m[6])
    return int(m[1]), int(m[2]), x, y


def virtual_screen(win):
    """(x, y, width, height) of the whole desktop, across all monitors."""
    if IS_WIN:
        return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
                user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))
    return 0, 0, win.winfo_screenwidth(), win.winfo_screenheight()


def describe_action(sc):
    a = sc["action"]
    if a in BRIGHTNESS_ACTIONS:
        return f"Brightness {'+' if a == 'bri_up' else '-'}{sc.get('step', 10)}%"
    return {"toggle": "Toggle", "on": "Turn on", "off": "Turn off"}.get(a, f"Profile: {sc.get('profile')}")


def next_brightness(base, direction, step):
    """New brightness for an up/down press. base 0 means 'currently off'.
    Up from off switches on at `step`%; down never switches the light off (0 = ignore)."""
    if base <= 0:
        return min(100, max(1, step)) if direction > 0 else 0
    return max(1, min(100, base + direction * step))


def no_activate(win):
    """Make a window click-through, always-on-top and unable to take keyboard focus."""
    if not IS_WIN:
        return
    try:
        win.update_idletasks()
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        style = user32.GetWindowLongPtrW(hwnd, -20)                      # GWL_EXSTYLE
        # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT
        user32.SetWindowLongPtrW(hwnd, -20, style | 0x08000000 | 0x80 | 0x20)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------ window scale ----
SCALE_MIN, SCALE_MAX, SCALE_STEP = 60, 160, 5
UI = {"dpi": 1.0, "user": 1.0}        # dpi = screen pixels per 96-dpi pixel; user = the "Window scale" setting
NAMED_FONTS = ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkFixedFont",
               "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont")
_FONTS, _BASE_PTS = {}, {}


def clamp_scale(value, default=100):
    """Any value -> a valid scale percentage (multiple of 5 between 60 and 160)."""
    try:
        value = int(round(float(value) / SCALE_STEP) * SCALE_STEP)
    except (TypeError, ValueError):
        return default
    return max(SCALE_MIN, min(SCALE_MAX, value))


def ui_factor():
    return UI["dpi"] * UI["user"]


def px(n):
    """A 96-dpi pixel size at the current scale (0 stays 0, anything else is at least 1)."""
    return 0 if n == 0 else max(1, int(round(n * ui_factor())))


def pxs(*values):
    return tuple(px(v) for v in values)


def font_px(points):
    return max(6, int(round(points * 4 / 3 * ui_factor())))


def fnt(points, weight="normal", family="Segoe UI"):
    """A shared named font; scale_fonts() resizes it (and every widget using it) later."""
    key = (family, points, weight)
    f = _FONTS.get(key)
    if f is None:
        f = _FONTS[key] = tkfont.Font(family=family, size=-font_px(points), weight=weight)
    return f


def scale_fonts(root):
    """Resize the explicit fonts and the Tk/ttk default fonts to the current scale."""
    for (_family, points, _weight), f in _FONTS.items():
        f.configure(size=-font_px(points))
    for name in NAMED_FONTS:
        try:
            f = tkfont.nametofont(name, root=root)
            if name not in _BASE_PTS:
                size = f.cget("size")
                _BASE_PTS[name] = size if size > 0 else -size * 72 / (UI["dpi"] * 96)
            f.configure(size=-font_px(_BASE_PTS[name]))
        except tk.TclError:
            pass


def center_on_screen(win, size=None):
    """Put a (not yet shown) window in the middle of the primary screen."""
    win.update_idletasks()
    w, h = size or (win.winfo_reqwidth(), win.winfo_reqheight())
    x = max(0, (win.winfo_screenwidth() - w) // 2)
    y = max(0, (win.winfo_screenheight() - h) // 2)
    win.geometry(f"+{x}+{y}")


def parse_hosts(text):
    """'192.168.1.5, 192.168.1.6 ;x' -> (['192.168.1.5', '192.168.1.6'], ['x']). Order kept, no duplicates."""
    good, bad = [], []
    for token in re.split(r"[,;\s]+", text.strip()):
        if not token:
            continue
        try:
            ipaddress.ip_address(token)
        except ValueError:
            if token not in bad:
                bad.append(token)
            continue
        if token not in good:
            good.append(token)
    return good, bad


def round_rect(canvas, x0, y0, x1, y1, r, **kw):
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1,
           x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return canvas.create_polygon(pts, smooth=True, **kw)


NIN_BALLOONUSERCLICK = 0x0405     # Windows: the user clicked a notification that came from a tray icon


def hook_balloon_click(icon, on_click):
    """pystray ignores the 'notification was clicked' message. Wrap its window-message handler so
    clicking a notification calls on_click(). Returns False if pystray's internals differ."""
    try:
        handlers = icon._message_handlers
        try:
            from pystray._util import win32 as w32
            key = w32.WM_NOTIFY
        except Exception:  # noqa: BLE001
            key = next(k for k, v in handlers.items() if getattr(v, "__name__", "") == "_on_notify")
        original = handlers[key]
    except Exception:  # noqa: BLE001
        return False

    def handler(wparam, lparam):
        if lparam == NIN_BALLOONUSERCLICK:
            try:
                on_click()
            except Exception:  # noqa: BLE001
                pass
        return original(wparam, lparam)

    handlers[key] = handler
    return True


# ------------------------------------------------------------------- icon ----
def make_icon(size=64):
    if Image is None:
        return None
    s = 256
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((8, 8, s - 8, s - 8), radius=56, fill=(26, 156, 60, 255))
    c = s // 2
    d.arc((c - 64, c - 56, c + 64, c + 72), start=-60, end=240, fill="white", width=22)
    d.rounded_rectangle((c - 11, 38, c + 11, c + 10), radius=11, fill="white")
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    return img.resize((size, size), resample)


# ------------------------------------------------------------------ schedules ----
# Rules stored ON the device (the Tapo app's per-device "Schedule"): they keep running with the PC off.
# Wire format: confirmed by a tested open-source implementation and by reading back rules made in the app.
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_BITS = [2, 4, 8, 16, 32, 64, 1]        # Mon..Sun. Sunday = 1 ... Saturday = 64; Mon-Fri = 62, every day = 127
MAX_SUN_OFFSET = 360                       # minutes (+-6 h), the limit the device itself enforces


class RuleError(ValueError):
    """A rule the user typed in is not valid (message is shown to them)."""


def days_to_mask(days):
    return sum(DAY_BITS[i] for i in days)


def mask_to_days(mask):
    return [i for i, bit in enumerate(DAY_BITS) if int(mask) & bit]


def rule_days_text(rule):
    if rule.get("mode") == "once":
        return "Once"
    days = mask_to_days(rule.get("week_day", 0))
    if len(days) == 7:
        return "Every day"
    if days == [0, 1, 2, 3, 4]:
        return "Mon-Fri"
    if days == [5, 6]:
        return "Sat-Sun"
    return ", ".join(DAY_NAMES[i] for i in days) or "(no days)"


def rule_when_text(rule):
    kind, minutes = rule.get("s_type", "normal"), int(rule.get("s_min", 0))
    clock = f"{minutes // 60:02d}:{minutes % 60:02d}"
    if kind == "normal":
        return clock
    offset = int(rule.get("time_offset", 0))
    sun = "sunrise" if kind == "sunrise" else "sunset"
    text = sun if offset == 0 else f"{abs(offset)} min {'before' if offset < 0 else 'after'} {sun}"
    return f"{text} (about {clock})" if minutes else text


def rule_state_text(rule):
    st = rule.get("desired_states") or {}
    parts = ["Turn on" if st.get("on") else "Turn off"]
    if st.get("on"):
        if st.get("brightness"):
            parts.append(f"{st['brightness']}%")
        if st.get("hue") or st.get("saturation"):
            parts.append("color")
        elif st.get("color_temp"):
            parts.append(f"{st['color_temp']} K")
    if st.get("transition_period"):
        parts.append(f"fade {st['transition_period'] / 1000:g}s")
    return " · ".join(parts)


def first_fire_date(now, hour, minute, mask):
    """The date the Tapo app stamps on a new rule: the next day it can fire (the device recalculates it)."""
    for add in range(8):
        day = now + timedelta(days=add)
        if mask is not None and not int(mask) & DAY_BITS[day.weekday()]:
            continue
        if add == 0 and (hour, minute) <= (now.hour, now.minute):
            continue
        return day.date()
    return now.date()


def build_states(on, is_light, brightness=None, color_temp=None, hsv=None, fade_s=0):
    """desired_states for a rule. Plugs only take on/off; bulbs take the same keys the app writes."""
    st = {"on": bool(on)}
    if not is_light:
        return st
    if on:
        if brightness:
            st["brightness"] = int(brightness)
        if color_temp:
            st.update(color_temp=int(color_temp), hue=0, saturation=0)
        elif hsv:
            st.update(hue=int(hsv[0]), saturation=int(hsv[1]), color_temp=0)
    if fade_s:
        st["transition_period"] = int(round(float(fade_s) * 1000))
    if len(st) > 1:
        st["auto"] = False
    return st


def build_rule(kind, hour, minute, offset, mask, states, enabled, now, base=None):
    """The dict the device expects for add_schedule_rule / edit_schedule_rule.
    kind: 'normal' | 'sunrise' | 'sunset'.  mask: None = fire once, otherwise a weekday bitmask."""
    if kind == "normal":
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise RuleError("The time must be between 00:00 and 23:59.")
        s_min, offset = hour * 60 + minute, 0
    elif kind in ("sunrise", "sunset"):
        if abs(offset) > MAX_SUN_OFFSET:
            raise RuleError(f"The offset can be at most {MAX_SUN_OFFSET} minutes (6 hours) either way.")
        s_min = 0                               # the device works out sunrise/sunset itself
    else:
        raise RuleError("Choose when the rule should fire.")
    if mask is not None and not int(mask) & 127:
        raise RuleError("Pick at least one day.")
    day = first_fire_date(now, hour, minute, mask) if kind == "normal" else now.date()
    rule = dict(base or {})
    rule.update(enable=bool(enabled), year=day.year, month=day.month, day=day.day, time_offset=int(offset),
                week_day=0 if mask is None else int(mask) & 127, s_min=s_min, e_min=0, s_type=kind,
                e_type="normal", e_action="none", mode="once" if mask is None else "repeat",
                desired_states=states)
    return rule


def describe_next(nxt, rules):
    if not nxt or not nxt.get("s_time"):
        return "No upcoming event."
    when = datetime.fromtimestamp(nxt["s_time"])
    minutes = int((when - datetime.now()).total_seconds() // 60)
    rel = "now" if minutes < 1 else f"in {minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"in {minutes} min"
    rule = next((r for r in rules if r.get("id") == nxt.get("id")), None) or {"desired_states": nxt.get("desired_states", {})}
    return f"Next: {when:%a %d %b %H:%M} ({rel}) - {rule_state_text(rule)}"


def describe_timer(cd):
    rules = (cd or {}).get("rule_list") or []
    if not rules:
        return "No timer set."
    r = rules[0]
    verb = "on" if (r.get("desired_states") or {}).get("on") else "off"
    remain = int(r.get("remain", 0))
    if r.get("enable") and remain > 0:
        return f"Timer running: switches {verb} in {remain // 3600} h {remain % 3600 // 60} min {remain % 60} s."
    return f"No timer running (last used: {int(r.get('delay', 0)) // 60} min, then {verb})."


def backup_dir():
    folder = os.path.join(os.path.dirname(config_path()), "backups")
    os.makedirs(folder, exist_ok=True)
    return folder


def save_backup(label, state):
    """Write the device's current rules to a file before anything is changed."""
    safe = re.sub(r"[^\w.-]+", "_", label).strip("_") or "device"
    path = os.path.join(backup_dir(), f"{safe}_{datetime.now():%Y%m%d_%H%M%S_%f}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"device": label, "saved": datetime.now().isoformat(timespec="seconds"),
                   "enabled": state["enabled"], "rules": state["rules"], "timer": state["timer"]}, f, indent=2)
    for old in sorted(n for n in os.listdir(backup_dir()) if n.startswith(safe + "_"))[:-30]:   # keep the newest 30
        try:
            os.remove(os.path.join(backup_dir(), old))
        except OSError:
            pass
    return path


async def sched_query(dev, method, params):
    res = await dev.protocol.query({method: params}, retry_count=1)
    return res.get(method) if isinstance(res, dict) else res


async def sched_read(dev):
    rules, head = [], {}
    for _ in range(10):                                   # pages, in case a device has many rules
        head = await sched_query(dev, "get_schedule_rules", {"start_index": len(rules)}) or {}
        page = head.get("rule_list") or []
        rules += page
        if not page or len(rules) >= int(head.get("sum", len(rules))):
            break
    return {"enabled": bool(head.get("enable")), "max": int(head.get("schedule_rule_max_count", 32)),
            "rules": rules, "next": await sched_query(dev, "get_next_event", None) or {},
            "timer": await sched_query(dev, "get_countdown_rules", {"start_index": 0}) or {}}


async def sched_write(dev, method, rule):
    """add/edit a rule; if the device refuses the fade setting, retry once without it.
    Returns True when the fade had to be dropped."""
    try:
        await sched_query(dev, method, rule)
        return False
    except Exception:  # noqa: BLE001
        st = rule.get("desired_states") or {}
        if "transition_period" not in st:
            raise
        plain = dict(rule, desired_states={k: v for k, v in st.items() if k != "transition_period"})
        await sched_query(dev, method, plain)
        return True


async def sched_save_job(dev, rule, is_new, label):
    notes = []
    save_backup(label, await sched_read(dev))
    if await sched_write(dev, "add_schedule_rule" if is_new else "edit_schedule_rule", rule):
        notes.append("This device refused the fade setting, so the rule was saved without a fade.")
    state = await sched_read(dev)
    if rule.get("enable") and not state["enabled"]:
        try:
            await sched_query(dev, "set_schedule_all_enable", {"enable": True})
        except Exception as e:  # noqa: BLE001
            notes.append(f"Couldn't switch schedules on: {e}")
        state = await sched_read(dev)
        notes.append("Schedules were switched off on this device, so I switched them on - otherwise this rule "
                     "would never run." if state["enabled"] else
                     "Schedules are still switched OFF on this device, so the rule will not run. Use the "
                     "checkbox above, or the Schedule screen in the Tapo app.")
    return state, notes


async def sched_delete_job(dev, rule_id, label):
    save_backup(label, await sched_read(dev))
    await sched_query(dev, "remove_schedule_rules", {"remove_all": False, "rule_list": [{"id": rule_id}]})
    return await sched_read(dev), []


async def sched_master_job(dev, on, label):
    save_backup(label, await sched_read(dev))
    await sched_query(dev, "set_schedule_all_enable", {"enable": bool(on)})
    state = await sched_read(dev)
    return state, ([] if state["enabled"] == bool(on) else
                   ["The device did not change its master schedule switch. Use the Schedule screen in the "
                    "Tapo app for this one."])


async def sched_restore_job(dev, backup, label):
    save_backup(label + "_before_restore", await sched_read(dev))
    await sched_query(dev, "remove_schedule_rules", {"remove_all": True})
    notes = []
    for old in backup.get("rules", []):
        if await sched_write(dev, "add_schedule_rule", {k: v for k, v in old.items() if k != "id"}):
            notes.append("A fade setting was refused by the device and dropped from one restored rule.")
    if backup.get("enabled") is not None:
        try:
            await sched_query(dev, "set_schedule_all_enable", {"enable": bool(backup["enabled"])})
        except Exception as e:  # noqa: BLE001
            notes.append(f"Couldn't set the master schedule switch: {e}")
    return await sched_read(dev), list(dict.fromkeys(notes))


async def timer_job(dev, seconds, on, start):
    """Start or cancel the device's single countdown timer, then check that it really took."""
    cd = await sched_query(dev, "get_countdown_rules", {"start_index": 0}) or {}
    existing = (cd.get("rule_list") or [None])[0]
    if start:
        rule = {"enable": True, "delay": int(seconds), "remain": int(seconds), "desired_states": {"on": bool(on)}}
    elif existing:
        rule = dict(existing, enable=False)               # keep its settings, just disarm it
    else:
        return await sched_read(dev), ["There is no timer to cancel."]
    if existing:
        rule["id"] = existing.get("id", "C1")
    await sched_query(dev, "edit_countdown_rule" if existing else "add_countdown_rule", rule)
    state = await sched_read(dev)
    new = (state["timer"].get("rule_list") or [{}])[0]
    if start and not (new.get("enable") and int(new.get("remain", 0)) > 0):
        raise RuntimeError("The device accepted the request but did not start the timer.")
    if not start and new.get("enable"):
        raise RuntimeError("The device did not cancel the timer.")
    return state, []


# ----------------------------------------------------------- async plumbing ----
class AsyncRunner:
    """asyncio loop in a background thread; results return through a queue so all
    Tk calls stay on the main thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.results = queue.Queue()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, on_done):
        async def wrapper():
            try:
                res = await coro
                self.results.put((on_done, res, None))
            except Exception as e:  # noqa: BLE001
                self.results.put((on_done, None, e))

        asyncio.run_coroutine_threadsafe(wrapper(), self.loop)


async def update_all(devices, problems):
    results = await asyncio.gather(*(d.update() for d in devices), return_exceptions=True)
    ok = []
    for dev, res in zip(devices, results):
        if isinstance(res, Exception):
            problems.append(f"{dev.host}: {type(res).__name__}: {res}")
            try:
                await dev.disconnect()
            except Exception:  # noqa: BLE001
                pass
        else:
            ok.append(dev)
    return ok


VIRTUAL_ADAPTER_HINTS = ("virtual", "vmware", "vethernet", "hyper-v", "loopback", "bluetooth", "wsl",
                         "docker", "tap-", "vpn", "tailscale", "zerotier", "pseudo")


def local_networks():
    """IPv4 networks this PC is attached to, as (own_address, network) pairs.
    Virtual adapters are skipped and every network is capped at a /24 to keep scans quick."""
    pairs = []
    try:
        import ifaddr
        for adapter in ifaddr.get_adapters():
            name = (adapter.nice_name or adapter.name or "").lower()
            if any(hint in name for hint in VIRTUAL_ADAPTER_HINTS):
                continue
            pairs += [(ip.ip, ip.network_prefix) for ip in adapter.ips if ip.is_IPv4]
    except Exception:  # noqa: BLE001
        pairs = []
    if not pairs:   # no ifaddr: ask the OS for our main address and assume a /24
        addrs = set()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
                sk.connect(("8.8.8.8", 80))       # picks the outgoing interface; sends nothing
                addrs.add(sk.getsockname()[0])
        except OSError:
            pass
        try:
            addrs.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
        except OSError:
            pass
        pairs = [(a, 24) for a in addrs]
    nets, seen = [], set()
    for addr, prefix in pairs:
        try:
            ip = ipaddress.ip_address(addr)
            net = ipaddress.ip_network(f"{addr}/{max(int(prefix), 24)}", strict=False)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or not ip.is_private or net in seen:
            continue
        seen.add(net)
        nets.append((ip, net))
    return nets[:4]


async def probe_subnets(nets, creds, skip, say, problems):
    """Directly probe every address of the given networks; returns {host: device} for Tapo devices
    that answer. A direct message always gets its reply through the firewall, unlike a broadcast."""
    found = {}
    hosts = [str(h) for _, net in nets for h in net.hosts() if str(h) not in skip]
    gate, state = asyncio.Semaphore(48), {"done": 0}

    async def probe(host):
        async with gate:
            try:
                found[host] = await Discover.discover_single(host, credentials=creds, discovery_timeout=2)
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "UnsupportedDeviceError":
                    problems.append(f"{host}: unsupported device ({str(e).splitlines()[0][:140]})")
                # anything else (timeout, refused...) just means nothing Tapo lives at that address
            finally:
                state["done"] += 1
                if state["done"] % 20 == 0 or state["done"] == len(hosts):
                    say(f"Scanning your network … {state['done']}/{len(hosts)} addresses")

    if hosts:
        await asyncio.gather(*(probe(h) for h in hosts))
    return found


async def discover_job(creds, known=frozenset(), progress=None):
    """Find Tapo devices two ways: a broadcast on every real network adapter, then a direct probe of
    every address on the local subnet(s) - the probe works where broadcasts get lost (VPN/virtual
    adapters, firewalls dropping the replies)."""
    say = progress or (lambda _text: None)
    problems, found = [], {}
    nets = local_networks()
    own = {str(ip) for ip, _ in nets}

    async def on_unsupported(exc):
        problems.append(f"Unsupported: {str(exc).splitlines()[0][:160]}")

    for target in sorted({str(net.broadcast_address) for _, net in nets}) or ["255.255.255.255"]:
        say(f"Scanning {target} …")
        try:
            found.update(await Discover.discover(target=target, credentials=creds, discovery_timeout=4,
                                                 on_unsupported=on_unsupported))
        except Exception:  # noqa: BLE001
            pass
    found.update(await probe_subnets(nets, creds, set(known) | own | set(found), say, problems))
    problems = list(dict.fromkeys(problems))
    devs = await update_all([d for h, d in found.items() if h not in known], problems)
    return devs, problems


async def relocate_job(creds, lost, healthy_hosts, progress=None):
    """Look for saved devices whose address changed. `lost` is {device_id: info}; devices are
    recognised by their permanent device id, so a new IP address doesn't matter."""
    say = progress or (lambda _text: None)
    problems = []
    nets = local_networks()
    skip = set(healthy_hosts) | {str(ip) for ip, _ in nets}
    found = await probe_subnets(nets, creds, skip, say, problems)
    matches = []
    for dev in await update_all(list(found.values()), problems):
        if dev.device_id in lost:
            matches.append(dev)
        else:
            try:
                await dev.disconnect()
            except Exception:  # noqa: BLE001
                pass
    return matches


async def connect_hosts_job(hosts, creds):
    problems = []
    results = await asyncio.gather(
        *(Discover.discover_single(h, credentials=creds) for h in hosts), return_exceptions=True)
    devs = []
    for host, res in zip(hosts, results):
        if isinstance(res, Exception):
            problems.append(f"{host}: {type(res).__name__}: {res}")
        else:
            devs.append(res)
    devs = await update_all(devs, problems)
    return devs, problems


async def run_action(root, target, sc, profile):
    """Execute a shortcut action. Returns a short human-readable result."""
    await root.update()
    act = sc["action"]
    if act == "toggle":
        await (target.turn_off() if target.is_on else target.turn_on())
    elif act == "on":
        await target.turn_on()
    elif act == "off":
        await target.turn_off()
    elif act == "profile":
        light = target.modules.get(Module.Light)
        if light is None or profile is None:
            raise ValueError("this profile can't be applied to this device")
        await target.turn_on()
        bri, temp, hsv = profile.get("brightness"), profile.get("color_temp"), profile.get("hsv")
        if hsv and light.has_feature("hsv"):
            await light.set_hsv(int(hsv[0]), int(hsv[1]), int(bri or 100))
        else:
            if temp and light.has_feature("color_temp"):
                lo, hi = light.valid_temperature_range
                await light.set_color_temp(max(lo, min(hi, int(temp))))
            if bri and light.has_feature("brightness"):
                await light.set_brightness(int(bri))
    await root.update()
    return f"{target.alias}: {'ON' if target.is_on else 'OFF'}"


async def apply_brightness(root, target, st):
    """Send the newest requested brightness; keeps going until nothing newer is pending,
    so a held key (many presses) results in a few requests, not dozens."""
    light = target.modules.get(Module.Light)
    last, turned = None, False
    while st["target"] is not None and st["target"] != last:
        last = st["target"]
        if not turned and not target.is_on:
            await target.turn_on()
            turned = True
        await light.set_brightness(last)
    await root.update()
    return last


# --------------------------------------------------------------------- cards ----
async def rename_job(root, dev, new):
    """Rename a device ON the device (the Tapo app shows the new name too), then check it took."""
    if hasattr(dev, "set_alias"):
        await dev.set_alias(new)
    else:                                   # fallback: the raw request the Tapo app sends
        await dev.protocol.query({"set_device_info": {"nickname": base64.b64encode(new.encode()).decode()}})
    await root.update()
    if dev.alias != new:
        raise RuntimeError("the device did not accept the new name")
    return new


def ellipsize(text, font, width):
    """Shorten text with an ellipsis so that it is at most `width` pixels wide in `font`."""
    if font.measure(text) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid].rstrip() + "…") <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…" if lo else "…"


def fmt(value, unit, digits=1):
    return "—" if value is None else f"{value:.{digits}f} {unit}"


class DeviceCard(tk.Frame):
    """One device (or one outlet of a strip): a framed card. Header row = grip, power tile, name/model,
    ON/OFF, status, Forget. Everything below it lives in `extra`, which is hidden when collapsed
    (then the header becomes a thin strip: grip + name on the left, a tiny power tile on the right)."""

    def __init__(self, parent, app, root_dev, dev):
        p = app.pal
        super().__init__(parent, bd=0, highlightthickness=1, bg=p["bg"],
                         highlightbackground=p["border"], highlightcolor=p["border"])
        self.app, self.root_dev, self.dev = app, root_dev, dev
        self.light = dev.modules.get(Module.Light)
        self.energy = dev.modules.get(Module.Energy)
        self.dragging = False
        self.collapsed = False
        self.bri = self.ct = None

        self.sz_big, self.sz_small = px(40), px(22)
        self.sz = self.sz_big
        self._hover = False
        self.f_name = fnt(10, "bold")
        self.f_model = fnt(8)

        self.body = ttk.Frame(self, padding=pxs(6, 4))
        self.body.pack(fill="both", expand=True)
        self.hdr = ttk.Frame(self.body)
        self.hdr.pack(fill="x")
        self.grip = ttk.Label(self.hdr, text="⠿", style="Muted.TLabel", cursor="fleur", anchor="center",
                              font=fnt(11, family="Segoe UI Symbol"), padding=pxs(4, 0))
        self.grip.bind("<ButtonPress-1>", lambda e: app.card_drag_start(self, self.grip, e.x_root, e.y_root))
        self.grip.bind("<B1-Motion>", lambda e: app.card_drag_move(e.x_root, e.y_root))
        self.grip.bind("<ButtonRelease-1>", lambda e: app.card_drag_finish(e.x_root, e.y_root))
        self.grip.bind("<Escape>", lambda _e: app.card_drag_cancel())
        self.grip.bind("<FocusOut>", lambda _e: app.card_drag_cancel())
        self.power = tk.Canvas(self.hdr, width=self.sz, height=self.sz, highlightthickness=0, bd=0)
        self.power.bind("<Button-1>", lambda _e: self.toggle())
        self.power.bind("<Enter>", lambda _e: self.set_hover(True))
        self.power.bind("<Leave>", lambda _e: self.set_hover(False))
        self.namebox = ttk.Frame(self.hdr)
        self.name_lbl = ttk.Label(self.namebox, text=dev.alias, font=fnt(10, "bold"))
        self.name_lbl.pack(side="left")
        self.model_lbl = ttk.Label(self.namebox, text=dev.model, style="Muted.TLabel", font=fnt(8))
        self.model_lbl.pack(side="left", padx=pxs(6, 0))
        for w in (self.namebox, self.name_lbl, self.model_lbl):
            w.bind("<Double-1>", lambda _e: app.open_rename(self))
        self.state_lbl = ttk.Label(self.hdr, width=4)
        self.status = ttk.Label(self.hdr, text="", style="Muted.TLabel")
        self.forget_btn = ttk.Button(self.hdr, text="Forget", command=lambda: app.forget_device(root_dev.host))
        self.layout_header()
        self.hdr.bind("<Configure>", self.fit_name)

        self.extra = ttk.Frame(self.body)
        self.extra.pack(fill="x", pady=pxs(2, 0))
        key = app.device_key(root_dev, dev)
        self.prio_var = tk.BooleanVar(value=key in app.priority)
        self.lock_var = tk.BooleanVar(value=key in app.locked)
        opts = ttk.Frame(self.extra)
        opts.pack(fill="x")
        ttk.Checkbutton(opts, text="Priority: confirm before toggling", variable=self.prio_var,
                        command=lambda: app.set_priority(key, self.prio_var.get())).pack(side="left")
        ttk.Checkbutton(opts, text="Disable toggling", variable=self.lock_var,
                        command=lambda: app.set_locked(key, self.lock_var.get())).pack(side="left", padx=pxs(12, 0))

        if self.energy:
            self.energy_lbl = ttk.Label(self.extra, font=fnt(9))
            self.energy_lbl.pack(anchor="w")

        if self.light:
            if self.light.has_feature("brightness"):
                self.bri = self._slider("Brightness", 1, 100, self.light.brightness, self.set_brightness)
            if self.light.has_feature("color_temp"):
                lo, hi = self.light.valid_temperature_range
                self.ct = self._slider("Temp (K)", lo, hi, self.light.color_temp or lo, self.set_temp)
            if self.light.has_feature("hsv"):
                ttk.Button(opts, text="Pick color…", command=self.pick_color).pack(side="right")
        self.refresh()
        if key in app.collapsed:
            self.set_collapsed(True)
        app.restyle(self)

    def _slider(self, label, lo, hi, val, cb):
        row = ttk.Frame(self.extra)
        row.pack(fill="x", pady=pxs(1, 0))
        ttk.Label(row, text=label, width=10, font=fnt(9)).pack(side="left")
        value = ttk.Label(row, width=5, anchor="e", font=fnt(9))
        value.pack(side="right")
        s = tk.Scale(row, from_=lo, to=hi, orient="horizontal", showvalue=False, width=px(10), sliderlength=px(16),
                     bd=1, highlightthickness=0, command=lambda v: value.config(text=str(int(float(v)))))
        s.set(val or lo)
        s.pack(side="left", fill="x", expand=True)

        def press(_e):
            self.dragging = True

        def release(_e):
            self.dragging = False
            cb(s.get())

        s.bind("<ButtonPress-1>", press)
        s.bind("<ButtonRelease-1>", release)
        return s

    def layout_header(self):
        for w in (self.grip, self.power, self.namebox, self.state_lbl, self.status, self.forget_btn):
            w.pack_forget()
        self.grip.pack(side="left", fill="y")
        if self.collapsed:
            self.power.pack(side="right")
            self.namebox.pack(side="left", fill="x", expand=True, padx=pxs(4, 8))
        else:
            self.forget_btn.pack(side="right")
            self.status.pack(side="right", padx=px(4))
            self.state_lbl.pack(side="right", padx=pxs(4, 0))
            self.power.pack(side="left", padx=pxs(2, 0))
            self.namebox.pack(side="left", fill="x", expand=True, padx=pxs(8, 8))

    def set_collapsed(self, on):
        self.collapsed = bool(on)
        if self.collapsed:
            self.extra.pack_forget()
        else:
            self.extra.pack(fill="x", pady=pxs(2, 0))
        self.body.configure(padding=pxs(6, 2) if self.collapsed else pxs(6, 4))
        self.sz = self.sz_small if self.collapsed else self.sz_big
        self.power.configure(width=self.sz, height=self.sz)
        self.layout_header()
        self.draw_power()
        self.after_idle(self.fit_name)

    def set_status(self, text):
        if self.status.cget("text") != text:
            self.status.config(text=text)
            self.after_idle(self.fit_name)

    def fit_name(self, _e=None):
        """Show the name (and the model, if there is room) without running under the buttons."""
        try:
            width = self.hdr.winfo_width()
            if width <= 1:
                return
            fixed = [self.grip, self.power] + ([] if self.collapsed else [self.state_lbl, self.status, self.forget_btn])
            avail = width - sum(w.winfo_reqwidth() for w in fixed) - px(32)
            name, model = self.dev.alias, self.dev.model
            full, mw = self.f_name.measure(name), self.f_model.measure(model) + px(8)
            if full + mw <= avail:
                shown, show_model = name, True
            elif full <= avail:
                shown, show_model = name, False
            else:
                shown, show_model = ellipsize(name, self.f_name, max(avail, 20)), False
            if self.name_lbl.cget("text") != shown:
                self.name_lbl.config(text=shown)
            if self.model_lbl.cget("text") != model:
                self.model_lbl.config(text=model)
            if show_model and not self.model_lbl.winfo_manager():
                self.model_lbl.pack(side="left", padx=pxs(6, 0))
            elif not show_model and self.model_lbl.winfo_manager():
                self.model_lbl.pack_forget()
        except tk.TclError:
            pass

    def set_hover(self, hover):
        self._hover = hover
        self.draw_power()

    def draw_power(self):
        """Rounded tile with the universal power symbol: green = on, red = off, grey = toggling disabled."""
        p, c, s = self.app.pal, self.power, self.sz
        locked = self.app.is_locked(self.app.device_key(self.root_dev, self.dev))
        fill = p["mute"] if locked else (p["ok"] if self.dev.is_on else p["bad"])
        ring = p["accent"] if (self._hover and not locked) else fill
        c.delete("all")
        c.configure(bg=p["bg"], cursor="arrow" if locked else "hand2")
        m = max(1, px(2))
        round_rect(c, m, m, s - m, s - m, int(s * 0.24), fill=fill, outline=ring, width=m)
        cx, cy, rad, w = s / 2, s / 2 + s * 0.04, s * 0.24, max(2, int(s * 0.085))
        c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, start=120, extent=300,
                     style="arc", width=w, outline="white")
        c.create_line(cx, cy - rad - s * 0.05, cx, cy, width=w, fill="white", capstyle="round")

    def refresh(self):
        on = self.dev.is_on
        self.draw_power()
        self.state_lbl.config(text="ON" if on else "OFF", style="Ok.TLabel" if on else "Bad.TLabel")
        self.fit_name()                      # the device may have been renamed in the Tapo app
        if self.energy:
            try:
                self.energy_lbl.config(
                    text=f"⚡ {fmt(self.energy.current_consumption, 'W')}   ·   "
                         f"today {fmt(self.energy.consumption_today, 'kWh', 2)}   ·   "
                         f"month {fmt(self.energy.consumption_this_month, 'kWh', 1)}")
            except Exception:  # noqa: BLE001
                self.energy_lbl.config(text="⚡ energy data unavailable")
        if self.light and not self.dragging:
            try:
                if self.bri and self.light.brightness:
                    self.bri.set(self.light.brightness)
                if self.ct and self.light.color_temp:
                    self.ct.set(self.light.color_temp)
            except Exception:  # noqa: BLE001
                pass

    def set_offline(self, err):
        self.set_status("offline" if err else "")

    def _send(self, coro_fn):
        self.set_status("…")

        async def job():
            await coro_fn()
            await self.root_dev.update()

        def done(_res, err):
            self.set_status("error" if err else "")
            if err:
                self.app.set_msg(f"{self.dev.alias}: {err}")
            self.refresh()
            self.app.refresh_tray()

        self.app.runner.run(job(), done)

    def toggle(self):
        key = self.app.device_key(self.root_dev, self.dev)
        if self.app.is_locked(key):
            self.app.set_msg(f"Toggling is disabled for {self.dev.alias}.")
            return
        self.app.confirm_risky(
            key, self.dev.alias, "toggle",
            lambda: self._send(self.dev.turn_off if self.dev.is_on else self.dev.turn_on))

    def set_brightness(self, v):
        self._send(lambda: self.light.set_brightness(int(v)))

    def set_temp(self, v):
        self._send(lambda: self.light.set_color_temp(int(v)))

    def pick_color(self):
        rgb, _hex = colorchooser.askcolor(title="Pick a color")
        if not rgb:
            return
        h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
        self._send(lambda: self.light.set_hsv(int(h * 360), int(s * 100), max(1, int(v * 100))))


# ------------------------------------------------------------------- dialogs ----
class BrightnessOSD(tk.Toplevel):
    """Windows-volume-style overlay at the top-left: borderless, click-through,
    always on top, never takes focus, fades out by itself."""
    VISIBLE_MS = 1400
    ALPHA = 0.97

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.withdraw()
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", self.ALPHA)
        self.s = ui_factor()
        self.w, self.h = int(300 * self.s), int(78 * self.s)
        self.canvas = tk.Canvas(self, width=self.w, height=self.h, highlightthickness=0, bd=0)
        self.canvas.pack()
        self.geometry(f"{self.w}x{self.h}+{int(24 * self.s)}+{int(24 * self.s)}")
        self._hide_job = self._fade_job = None
        self._prepared = False

    def show(self, name, value, off=False):
        p, s, c, w, h = self.app.pal, self.s, self.canvas, self.w, self.h
        c.delete("all")
        c.configure(bg=p["bg"])
        c.create_rectangle(0, 0, w - 1, h - 1, outline=p["border"], fill=p["bg"])
        c.create_text(int(20 * s), int(25 * s), text="\u2600", fill=p["accent"],
                      font=fnt(16, family="Segoe UI Symbol"))
        c.create_text(int(42 * s), int(25 * s), anchor="w", fill=p["fg"], font=fnt(10),
                      text=name if len(name) <= 24 else name[:23] + "\u2026")
        c.create_text(w - int(18 * s), int(25 * s), anchor="e", fill=p["fg"],
                      font=fnt(12, "bold"), text="Off" if off else f"{value}%")
        x0, x1, y, thick = int(18 * s), w - int(18 * s), int(56 * s), max(4, int(6 * s))
        c.create_line(x0, y, x1, y, width=thick, fill=p["border"], capstyle="round")
        x = x0 + (x1 - x0) * (0 if off else value) / 100
        if not off and value > 0:
            c.create_line(x0, y, x, y, width=thick, fill=p["accent"], capstyle="round")
        r = int(9 * s)
        c.create_oval(x - r, y - r, x + r, y + r, width=2,
                      fill=p["mute"] if off else p["fg"], outline=p["accent"])

        if self._fade_job:
            self.after_cancel(self._fade_job)
            self._fade_job = None
        self.attributes("-alpha", self.ALPHA)
        if self.state() == "withdrawn":
            if not self._prepared:
                no_activate(self)
                self._prepared = True
            self.deiconify()
        self.lift()
        if self._hide_job:
            self.after_cancel(self._hide_job)
        self._hide_job = self.after(self.VISIBLE_MS, self._fade, self.ALPHA)

    def _fade(self, alpha):
        self._hide_job = None
        alpha -= 0.16
        if alpha <= 0.05:
            self.withdraw()
            self._fade_job = None
            return
        self.attributes("-alpha", alpha)
        self._fade_job = self.after(25, self._fade, alpha)


class ConfirmDialog(tk.Toplevel):
    """Always-on-top yes/cancel prompt. Safe choice (Cancel) has the focus; Y = yes, Esc = cancel."""

    def __init__(self, app, message, on_yes, on_closed):
        super().__init__(app)
        self.on_yes, self.on_closed, self.done = on_yes, on_closed, False
        self.title("Priority device")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        ttk.Label(self, text=message, padding=pxs(22, 20), wraplength=px(380), justify="left",
                  font=fnt(10)).pack()
        row = ttk.Frame(self, padding=pxs(12, 0, 12, 14))
        row.pack(anchor="e")
        yes = ttk.Button(row, text="Yes, continue", command=lambda: self.finish(True))
        self.no = ttk.Button(row, text="Cancel", command=lambda: self.finish(False))
        yes.pack(side="left", padx=px(4))
        self.no.pack(side="left", padx=px(4))
        self.bind("<Escape>", lambda _e: self.finish(False))
        self.bind("<y>", lambda _e: self.finish(True))
        self.bind("<Y>", lambda _e: self.finish(True))
        self.bind("<Return>", self.on_return)
        self.protocol("WM_DELETE_WINDOW", lambda: self.finish(False))
        app.restyle(self)
        self.update_idletasks()
        x = (self.winfo_screenwidth() - self.winfo_reqwidth()) // 2
        y = (self.winfo_screenheight() - self.winfo_reqheight()) // 3
        self.geometry(f"+{x}+{y}")
        self.lift()
        self.focus_force()
        self.no.focus_set()

    def on_return(self, _e):
        try:
            self.focus_get().invoke()
        except (AttributeError, tk.TclError):
            self.finish(False)

    def finish(self, yes):
        if self.done:
            return
        self.done = True
        self.destroy()
        self.on_closed()
        if yes:
            self.on_yes()


class AddDevicesDialog(tk.Toplevel):
    """Type or paste one or several IP addresses, separated by commas."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Add devices")
        self.resizable(False, False)
        self.transient(app)
        pad = {"padx": 12, "pady": 4}
        ttk.Label(self, text="IP addresses of your Tapo devices").grid(row=0, column=0, sticky="w", **pad)
        self.txt = tk.Text(self, width=46, height=4, wrap="word", font=fnt(10))
        self.txt.grid(row=1, column=0, **pad)
        ttk.Label(self, text="Separate several with commas, e.g.  192.168.1.201, 192.168.1.202",
                  style="Muted.TLabel").grid(row=2, column=0, sticky="w", **pad)
        ttk.Label(self, text="Tip: no router login needed. In the Tapo app open the device, tap the gear "
                             "icon, then Device info - the IP address is listed there.",
                  style="Muted.TLabel", wraplength=px(380), justify="left").grid(row=3, column=0, sticky="w", **pad)
        btns = ttk.Frame(self)
        btns.grid(row=4, column=0, pady=pxs(6, 12))
        ttk.Button(btns, text="Add", command=self.add).pack(side="left", padx=px(6))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=px(6))
        self.bind("<Escape>", lambda _e: self.destroy())
        app.restyle(self)
        center_on_screen(self)
        self.grab_set()
        self.txt.focus_set()

    def add(self):
        good, bad = parse_hosts(self.txt.get("1.0", "end"))
        if bad:
            messagebox.showerror("Add devices", "These don't look like IP addresses:\n\n" + ", ".join(bad),
                                 parent=self)
            return
        if not good:
            messagebox.showerror("Add devices", "Enter at least one IP address.", parent=self)
            return
        self.destroy()
        self.app.add_hosts(good)


class ScheduleDialog(tk.Toplevel):
    """Create or edit one rule stored on the device."""

    def __init__(self, app, root, rule=None):
        super().__init__(app)
        self.app, self.root_dev, self.rule = app, root, rule
        self.title(f"{'Edit rule' if rule else 'New rule'} - {root.alias}")
        self.resizable(False, False)
        self.transient(app)
        self.light = root.modules.get(Module.Light)
        r = rule or {}
        st = r.get("desired_states") or {}
        pad = {"padx": 8, "pady": 4}

        # ---- when
        when = ttk.LabelFrame(self, text="When", padding=px(8))
        when.grid(row=0, column=0, sticky="ew", **pad)
        self.kind = tk.StringVar(value=r.get("s_type", "normal"))
        for col, (label, val) in enumerate((("At a set time", "normal"), ("At sunrise", "sunrise"),
                                            ("At sunset", "sunset"))):
            ttk.Radiobutton(when, text=label, value=val, variable=self.kind,
                            command=self.on_kind).grid(row=0, column=col, sticky="w", padx=px(6))
        minutes = int(r.get("s_min", 480)) if r.get("s_type", "normal") == "normal" else 480
        self.hour, self.minute = tk.StringVar(value=f"{minutes // 60:02d}"), tk.StringVar(value=f"{minutes % 60:02d}")
        self.offset = tk.StringVar(value=str(int(r.get("time_offset", 0))))
        self.time_row = ttk.Frame(when)
        ttk.Spinbox(self.time_row, from_=0, to=23, width=4, wrap=True, format="%02.0f",
                    textvariable=self.hour).pack(side="left")
        ttk.Label(self.time_row, text="  :  ").pack(side="left")
        ttk.Spinbox(self.time_row, from_=0, to=59, width=4, wrap=True, format="%02.0f",
                    textvariable=self.minute).pack(side="left")
        self.off_row = ttk.Frame(when)
        ttk.Spinbox(self.off_row, from_=-MAX_SUN_OFFSET, to=MAX_SUN_OFFSET, increment=5, width=6,
                    textvariable=self.offset).pack(side="left")
        ttk.Label(self.off_row, text="  minutes from then (negative = before, up to 6 hours)").pack(side="left")
        self.time_row.grid(row=1, column=0, columnspan=3, sticky="w", padx=px(6), pady=pxs(8, 0))
        self.off_row.grid(row=1, column=0, columnspan=3, sticky="w", padx=px(6), pady=pxs(8, 0))
        self.on_kind()

        # ---- repeat
        rep = ttk.LabelFrame(self, text="Repeat", padding=px(8))
        rep.grid(row=1, column=0, sticky="ew", **pad)
        self.repeat = tk.StringVar(value="once" if r.get("mode") == "once" else "repeat")
        mask = int(r.get("week_day", 127)) if r.get("mode") == "repeat" else 127
        ttk.Radiobutton(rep, text="Once", value="once", variable=self.repeat,
                        command=self.on_repeat).grid(row=0, column=0, sticky="w", padx=px(6))
        ttk.Radiobutton(rep, text="On these days", value="repeat", variable=self.repeat,
                        command=self.on_repeat).grid(row=0, column=1, columnspan=3, sticky="w", padx=px(6))
        self.day_vars = [tk.BooleanVar(value=bool(mask & DAY_BITS[i])) for i in range(7)]
        self.day_boxes = []
        for i in range(7):
            box = ttk.Checkbutton(rep, text=DAY_NAMES[i], variable=self.day_vars[i])
            box.grid(row=1, column=i, padx=px(4), pady=pxs(6, 0))
            self.day_boxes.append(box)
        self.on_repeat()

        # ---- action
        act = ttk.LabelFrame(self, text="Action", padding=px(8))
        act.grid(row=2, column=0, sticky="ew", **pad)
        self.on_var = tk.IntVar(value=1 if (not rule or st.get("on")) else 0)
        ttk.Radiobutton(act, text="Turn on", value=1, variable=self.on_var).grid(row=0, column=0, padx=px(6))
        ttk.Radiobutton(act, text="Turn off", value=0, variable=self.on_var).grid(row=0, column=1, padx=px(6))
        self.enabled = tk.BooleanVar(value=r.get("enable", True))
        ttk.Checkbutton(act, text="Rule is enabled", variable=self.enabled).grid(row=0, column=2, padx=pxs(24, 0))

        # ---- lighting (bulbs and light strips only)
        row = 3
        if self.light:
            can_temp, can_color = self.light.has_feature("color_temp"), self.light.has_feature("hsv")
            box = ttk.LabelFrame(self, text="Lighting (used when turning on; fade also applies when turning off)",
                                 padding=px(8))
            box.grid(row=row, column=0, sticky="ew", **pad)
            row += 1
            self.use_bri = tk.BooleanVar(value=st.get("brightness") is not None)
            self.bri = tk.Scale(box, from_=1, to=100, orient="horizontal", length=px(220))
            self.bri.set(st.get("brightness") or 100)
            if self.light.has_feature("brightness"):
                ttk.Checkbutton(box, text="Brightness", variable=self.use_bri).grid(row=0, column=0, sticky="w")
                self.bri.grid(row=0, column=1, columnspan=2, sticky="w")
            colored = bool(st.get("hue") or st.get("saturation"))
            self.mode = tk.StringVar(value="color" if colored else "temp" if st.get("color_temp") else "none")
            self.hsv = [int(st.get("hue", 0)), int(st.get("saturation", 0))] if colored else None
            ttk.Radiobutton(box, text="Keep current color", value="none",
                            variable=self.mode).grid(row=1, column=0, columnspan=3, sticky="w")
            self.temp = tk.Scale(box, from_=2500, to=6500, orient="horizontal", length=px(220))
            if can_temp:
                try:
                    lo, hi = self.light.valid_temperature_range
                    self.temp.configure(from_=lo, to=hi)
                except Exception:  # noqa: BLE001
                    lo = 2500
                self.temp.set(st.get("color_temp") or 3000)
                ttk.Radiobutton(box, text="White (K)", value="temp", variable=self.mode).grid(
                    row=2, column=0, sticky="w")
                self.temp.grid(row=2, column=1, columnspan=2, sticky="w")
            self.swatch = tk.Label(box, width=4, relief="sunken")
            if can_color:
                ttk.Radiobutton(box, text="Color", value="color", variable=self.mode).grid(
                    row=3, column=0, sticky="w")
                ttk.Button(box, text="Choose…", command=self.choose_color).grid(row=3, column=1, sticky="w")
                self.swatch.grid(row=3, column=2, sticky="w")
                self.paint_swatch()
            ttk.Label(box, text="Fade (seconds)").grid(row=4, column=0, sticky="w", pady=pxs(6, 0))
            self.fade = tk.Scale(box, from_=0, to=60, orient="horizontal", length=px(220))
            self.fade.set(int((st.get("transition_period") or 0) / 1000))
            self.fade.grid(row=4, column=1, columnspan=2, sticky="w", pady=pxs(6, 0))
            if app.profiles:
                ttk.Label(box, text="Fill from profile").grid(row=5, column=0, sticky="w", pady=pxs(6, 0))
                self.prof_cb = ttk.Combobox(box, state="readonly", values=list(app.profiles), width=22)
                self.prof_cb.grid(row=5, column=1, columnspan=2, sticky="w", pady=pxs(6, 0))
                self.prof_cb.bind("<<ComboboxSelected>>", self.fill_profile)

        btns = ttk.Frame(self)
        btns.grid(row=row, column=0, pady=px(10))
        ttk.Button(btns, text="Save to device", command=self.save).pack(side="left", padx=px(6))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=px(6))
        self.bind("<Escape>", lambda _e: self.destroy())
        app.restyle(self)
        center_on_screen(self)
        self.grab_set()

    def on_kind(self):
        if self.kind.get() == "normal":
            self.off_row.grid_remove()
            self.time_row.grid()
        else:
            self.time_row.grid_remove()
            self.off_row.grid()

    def on_repeat(self):
        for box in self.day_boxes:
            box.state(["!disabled"] if self.repeat.get() == "repeat" else ["disabled"])

    def paint_swatch(self):
        if self.hsv:
            r, g, b = colorsys.hsv_to_rgb(self.hsv[0] / 360, self.hsv[1] / 100, 1)
            self.swatch.config(bg="#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255)))

    def choose_color(self):
        rgb, _ = colorchooser.askcolor(title="Pick a color", parent=self)
        if rgb:
            h, sat, _v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
            self.hsv = [int(h * 360), int(sat * 100)]
            self.mode.set("color")
            self.paint_swatch()

    def fill_profile(self, _e=None):
        p = self.app.profiles.get(self.prof_cb.get())
        if not p:
            return
        self.use_bri.set(p.get("brightness") is not None)
        if p.get("brightness") is not None:
            self.bri.set(p["brightness"])
        if p.get("hsv"):
            self.hsv = list(p["hsv"])
            self.mode.set("color")
            self.paint_swatch()
        elif p.get("color_temp"):
            self.mode.set("temp")
            self.temp.set(p["color_temp"])
        else:
            self.mode.set("none")

    def save(self):
        try:
            kind = self.kind.get()
            hour = minute = offset = 0
            if kind == "normal":
                hour, minute = int(float(self.hour.get())), int(float(self.minute.get()))
            else:
                offset = int(float(self.offset.get()))
            mask = None
            if self.repeat.get() == "repeat":
                mask = days_to_mask([i for i, v in enumerate(self.day_vars) if v.get()])
            extra = {}
            if self.light:
                mode = self.mode.get()
                if mode == "color" and not self.hsv:
                    raise RuleError("Choose a color first.")
                extra = dict(brightness=int(self.bri.get()) if self.use_bri.get() else None,
                             color_temp=int(self.temp.get()) if mode == "temp" else None,
                             hsv=self.hsv if mode == "color" else None, fade_s=self.fade.get())
            states = build_states(bool(self.on_var.get()), self.light is not None, **extra)
            rule = build_rule(kind, hour, minute, offset, mask, states, self.enabled.get(),
                              self.app.device_now(self.root_dev), base=self.rule)
        except RuleError as e:
            messagebox.showerror("Rule", str(e), parent=self)
            return
        except ValueError:
            messagebox.showerror("Rule", "Please enter whole numbers in the time fields.", parent=self)
            return
        if self.app.sched_save(self.root_dev, rule, self.rule is None):
            self.destroy()


class CaptureDialog(tk.Toplevel):
    """Press a key combination; result = {'mods', 'vk', 'label'} or None."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.title("Record shortcut")
        self.geometry(f"{px(340)}x{px(130)}")
        self.resizable(False, False)
        self.transient(parent)
        self.result = None
        ttk.Label(self, text="Press the key combination you want…\n(Esc to cancel)",
                  justify="center", padding=px(14)).pack()
        self.hint = ttk.Label(self, text="", style="Warn.TLabel")
        self.hint.pack()
        self.bind("<KeyPress>", self.on_key)
        app.restyle(self)
        center_on_screen(self, (px(340), px(130)))
        self.grab_set()
        self.focus_force()

    def on_key(self, e):
        if e.keysym == "Escape":
            self.destroy()
            return
        if e.keysym in MODIFIER_KEYSYMS:
            return
        mods, names = current_modifiers()
        if not mods:
            self.hint.config(text="Include Ctrl, Alt, Shift or Win in the combination.")
            return
        key = e.keysym.upper() if len(e.keysym) == 1 else e.keysym
        self.result = {"mods": mods, "vk": int(e.keycode), "label": "+".join(names + [key])}
        self.destroy()


class RenameDialog(tk.Toplevel):
    """Small prompt to rename a device (the name is changed on the device itself)."""

    def __init__(self, app, card):
        super().__init__(app)
        self.app, self.card = app, card
        self.title("Rename device")
        self.resizable(False, False)
        self.transient(app)
        ttk.Label(self, text="New name (also changes it in the Tapo app)", padding=pxs(14, 12, 14, 4)).pack(anchor="w")
        self.name_var = tk.StringVar(value=card.dev.alias)
        self.entry = ttk.Entry(self, textvariable=self.name_var, width=36)
        self.entry.pack(padx=px(14), pady=px(4))
        btns = ttk.Frame(self, padding=pxs(0, 6, 0, 12))
        btns.pack()
        ttk.Button(btns, text="Rename", command=self.save).pack(side="left", padx=px(6))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=px(6))
        self.bind("<Return>", lambda _e: self.save())
        self.bind("<Escape>", lambda _e: self.destroy())
        app.restyle(self)
        center_on_screen(self)
        self.grab_set()
        self.entry.focus_set()
        self.entry.select_range(0, "end")
        self.entry.icursor("end")

    def save(self):
        new = self.name_var.get().strip()
        if not 1 <= len(new) <= 32:
            messagebox.showerror("Rename device", "The name must be 1 to 32 characters long.", parent=self)
            return
        card = self.card
        self.destroy()
        if new != card.dev.alias:
            self.app.rename_device(card, new)


class ProfileDialog(tk.Toplevel):
    def __init__(self, app, name=None):
        super().__init__(app)
        self.app, self.old_name = app, name
        self.title("Lighting profile")
        self.resizable(False, False)
        self.transient(app)
        p = (app.profiles.get(name) if name else None) or {}
        self.hsv = p.get("hsv")
        pad = {"padx": 8, "pady": 4}

        ttk.Label(self, text="Name").grid(row=0, column=0, sticky="w", **pad)
        self.name_var = tk.StringVar(value=name or "")
        ttk.Entry(self, textvariable=self.name_var, width=28).grid(row=0, column=1, columnspan=2, **pad)

        self.use_bri = tk.BooleanVar(value=p.get("brightness") is not None)
        ttk.Checkbutton(self, text="Brightness", variable=self.use_bri).grid(row=1, column=0, sticky="w", **pad)
        self.bri = tk.Scale(self, from_=1, to=100, orient="horizontal", length=px(200))
        self.bri.set(p.get("brightness") or 100)
        self.bri.grid(row=1, column=1, columnspan=2, **pad)

        self.mode = tk.StringVar(value="color" if self.hsv else "temp" if p.get("color_temp") else "none")
        ttk.Radiobutton(self, text="Keep current color", variable=self.mode, value="none").grid(
            row=2, column=0, columnspan=3, sticky="w", **pad)
        ttk.Radiobutton(self, text="White temperature (K)", variable=self.mode, value="temp").grid(
            row=3, column=0, sticky="w", **pad)
        self.temp = tk.Scale(self, from_=2500, to=6500, orient="horizontal", length=px(200))
        self.temp.set(p.get("color_temp") or 3000)
        self.temp.grid(row=3, column=1, columnspan=2, **pad)
        ttk.Radiobutton(self, text="Color", variable=self.mode, value="color").grid(
            row=4, column=0, sticky="w", **pad)
        ttk.Button(self, text="Choose…", command=self.choose_color).grid(row=4, column=1, sticky="w", **pad)
        self.swatch = tk.Label(self, width=4, relief="sunken")
        self.swatch.grid(row=4, column=2, sticky="w", **pad)
        self.paint_swatch()

        btns = ttk.Frame(self)
        btns.grid(row=5, column=0, columnspan=3, pady=px(10))
        ttk.Button(btns, text="Save", command=self.save).pack(side="left", padx=px(6))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=px(6))
        app.restyle(self)
        center_on_screen(self)
        self.grab_set()

    def paint_swatch(self):
        if self.hsv:
            r, g, b = colorsys.hsv_to_rgb(self.hsv[0] / 360, self.hsv[1] / 100, 1)
            self.swatch.config(bg="#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255)))

    def choose_color(self):
        rgb, _ = colorchooser.askcolor(title="Pick a color", parent=self)
        if rgb:
            h, s, _v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
            self.hsv = [int(h * 360), int(s * 100)]
            self.mode.set("color")
            self.paint_swatch()

    def save(self):
        name = self.name_var.get().strip()
        if not name:
            messagebox.showerror("Profile", "Give the profile a name.", parent=self)
            return
        if name != self.old_name and name in self.app.profiles:
            messagebox.showerror("Profile", "A profile with that name already exists.", parent=self)
            return
        mode = self.mode.get()
        if mode == "color" and not self.hsv:
            messagebox.showerror("Profile", "Choose a color first.", parent=self)
            return
        prof = {"brightness": int(self.bri.get()) if self.use_bri.get() else None,
                "color_temp": int(self.temp.get()) if mode == "temp" else None,
                "hsv": self.hsv if mode == "color" else None}
        self.app.save_profile(self.old_name, name, prof)
        self.destroy()


class ShortcutDialog(tk.Toplevel):
    def __init__(self, app, sc=None):
        super().__init__(app)
        self.app, self.sc = app, sc          # sc = the shortcut being edited, None when adding
        self.title("Edit shortcut" if sc else "New shortcut")
        self.resizable(False, False)
        self.transient(app)
        self.targets = app.target_list()   # (label, host, child_id, is_light, dimmable, key)
        selected, self.offline = 0, None
        if sc:
            selected, self.targets, self.offline = app.edit_targets(sc, self.targets)
        self.hotkey = None
        pad = {"padx": 8, "pady": 4}
        self.grid_rowconfigure(2, minsize=px(38))

        ttk.Label(self, text="Device").grid(row=0, column=0, sticky="w", **pad)
        self.dev_cb = ttk.Combobox(self, state="readonly", width=38, values=[t[0] for t in self.targets])
        self.dev_cb.grid(row=0, column=1, columnspan=2, **pad)
        self.dev_cb.bind("<<ComboboxSelected>>", lambda _e: self.on_device())

        ttk.Label(self, text="Action").grid(row=1, column=0, sticky="w", **pad)
        self.act_cb = ttk.Combobox(self, state="readonly", width=38)
        self.act_cb.grid(row=1, column=1, columnspan=2, **pad)
        self.act_cb.bind("<<ComboboxSelected>>", lambda _e: self.on_action())

        self.prof_lbl = ttk.Label(self, text="Profile")
        self.prof_lbl.grid(row=2, column=0, sticky="w", **pad)
        self.prof_cb = ttk.Combobox(self, state="readonly", width=38)
        self.prof_cb.grid(row=2, column=1, columnspan=2, **pad)

        self.step_lbl = ttk.Label(self, text="Step (%)")
        self.step_lbl.grid(row=2, column=0, sticky="w", **pad)
        self.step_var = tk.StringVar(value="10")
        self.step_sp = ttk.Spinbox(self, from_=1, to=50, width=6, textvariable=self.step_var)
        self.step_sp.grid(row=2, column=1, sticky="w", **pad)
        self.step_hint = ttk.Label(self, text="hold the key to keep adjusting", style="Muted.TLabel")
        self.step_hint.grid(row=2, column=2, sticky="w", **pad)

        ttk.Label(self, text="Shortcut").grid(row=3, column=0, sticky="w", **pad)
        self.key_lbl = ttk.Label(self, text="(not set)", width=22, relief="sunken", padding=px(3))
        self.key_lbl.grid(row=3, column=1, sticky="w", **pad)
        ttk.Button(self, text="Record…", command=self.record).grid(row=3, column=2, **pad)

        self.prio_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(self, text="Priority device: confirm before toggling it",
                        variable=self.prio_var).grid(row=4, column=0, columnspan=3, sticky="w", **pad)

        btns = ttk.Frame(self)
        btns.grid(row=5, column=0, columnspan=3, pady=px(10))
        ttk.Button(btns, text="Save", command=self.save).pack(side="left", padx=px(6))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=px(6))

        if self.targets:
            self.dev_cb.current(selected)
            self.on_device()
        if sc:
            self.prefill(sc)
        app.restyle(self)
        center_on_screen(self)
        self.grab_set()

    def prefill(self, sc):
        label = next((a for a, code in ACTION_LABELS.items() if code == sc["action"]), None)
        if label in self.act_cb["values"]:
            self.act_cb.set(label)
            self.on_action()
        if sc["action"] == "profile":
            self.prof_cb.set(sc.get("profile") if sc.get("profile") in self.app.profiles else "")
        self.step_var.set(str(sc.get("step", 10)))
        self.hotkey = dict(sc["hotkey"])
        self.key_lbl.config(text=self.hotkey["label"])

    def on_device(self):
        _label, _host, _child, is_light, dimmable, key = self.targets[self.dev_cb.current()]
        previous = self.act_cb.get()
        self.prio_var.set(key in self.app.priority)
        acts = [a for a in ACTION_LABELS
                if (is_light or a != "Apply profile") and (dimmable or a not in ("Brightness up", "Brightness down"))]
        self.act_cb["values"] = acts
        self.act_cb.current(acts.index(previous) if self.sc and previous in acts else 0)
        self.on_action()

    def on_action(self):
        act = ACTION_LABELS.get(self.act_cb.get())
        for w in (self.prof_lbl, self.prof_cb, self.step_lbl, self.step_sp, self.step_hint):
            w.grid_remove()
        if act == "profile":
            self.prof_cb["values"] = list(self.app.profiles)
            if self.app.profiles:
                self.prof_cb.current(0)
            self.prof_lbl.grid()
            self.prof_cb.grid()
        elif act in BRIGHTNESS_ACTIONS:
            self.step_lbl.grid()
            self.step_sp.grid()
            self.step_hint.grid()

    def record(self):
        if self.sc:             # let go of the old key meanwhile, or pressing it would run the shortcut
            self.app.release_shortcut(self.sc)
        try:
            dlg = CaptureDialog(self, self.app)
            self.wait_window(dlg)
        finally:
            if self.sc:
                self.app.resume_shortcut(self.sc)
        if dlg.result:
            self.hotkey = dlg.result
            self.key_lbl.config(text=dlg.result["label"])

    def save(self):
        if self.dev_cb.current() < 0:
            messagebox.showerror("Shortcut", "Choose a device (connect one first).", parent=self)
            return
        action = ACTION_LABELS.get(self.act_cb.get())
        profile = self.prof_cb.get() if action == "profile" else None
        if action == "profile" and not profile:
            messagebox.showerror("Shortcut", "Choose a profile." if self.app.profiles
                                 else "Create a profile first (Profiles tab).", parent=self)
            return
        if not self.hotkey:
            messagebox.showerror("Shortcut", "Record a key combination.", parent=self)
            return
        step = 10
        if action in BRIGHTNESS_ACTIONS:
            try:
                step = int(self.step_var.get())
                if not 1 <= step <= 50:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Shortcut", "Step must be a whole number from 1 to 50.", parent=self)
                return
        label, host, child, _light, _dim, key = self.targets[self.dev_cb.current()]
        if self.sc and self.dev_cb.current() == self.offline:
            label = self.sc.get("device_name") or self.sc.get("host", "")   # without "(not connected)"
        sc = {"id": self.sc["id"] if self.sc else self.app.next_shortcut_id(),
              "device": key, "host": host, "child": child,
              "device_name": label,
              "action": action, "profile": profile, "hotkey": self.hotkey}
        if action in BRIGHTNESS_ACTIONS:
            sc["step"] = step
        if key is None:             # very old shortcut that was never matched to a device id
            del sc["device"]
        err = self.app.update_shortcut(self.sc, sc) if self.sc else self.app.add_shortcut(sc)
        if err:
            messagebox.showerror("Shortcut", err, parent=self)
            return
        if key is not None and self.prio_var.get() != (key in self.app.priority):
            self.app.set_priority(key, self.prio_var.get())     # keeps the Devices tab checkbox in sync
        self.destroy()


# ----------------------------------------------------------------------- app ----
class App(tk.Tk):
    def __init__(self, inst, background=False):
        super().__init__()
        self.inst = inst
        self.title("Tapo Desktop")
        self.runner = AsyncRunner()
        self.cfg = load_config()
        self.roots, self.cards, self.inflight = {}, {}, set()
        self.profiles = self.cfg.get("profiles", {})
        self.shortcuts = self.cfg.get("shortcuts", [])
        self.settings = {**DEFAULT_SETTINGS, **self.cfg.get("settings", {})}
        UI["dpi"] = self.winfo_fpixels("1i") / 96
        UI["user"] = clamp_scale(self.settings.get("ui_scale", 100)) / 100
        self.settings["ui_scale"] = int(round(UI["user"] * 100))
        if self.settings.get("card_view") not in ("list", "grid"):
            self.settings["card_view"] = "list"
        self.card_cols = 0                          # columns the cards are laid out in right now
        scale_fonts(self)
        self._scale_job = None
        self.sc_status = {}
        self.bri_state = {}
        self.scanning = False
        self.sched_data, self.sched_busy, self._sched_roots = None, False, []
        self.priority = set(self.cfg.get("priority", []))
        self.locked = set(self.cfg.get("locked", []))
        self.known = dict(self.cfg.get("known", {}))      # device_id -> {"host", "mac", "name"}
        self.fails, self.relocating = {}, False
        self.last_relocate, self.relocate_wait = -1e9, RELOCATE_MIN_WAIT
        self.confirming = set()
        self.card_order = list(self.cfg.get("card_order", []))   # device keys, top to bottom
        self.renaming = set()
        self.collapsed = set(self.cfg.get("collapsed", []))      # device keys shown as a thin strip
        self.card_drag = None
        self.tray = None
        self.quitting = False
        self.pal_name, self.pal = "light", PALETTES["light"]
        self.style = ttk.Style(self)
        self._geo_job = None
        self.restore_geometry()

        try:
            buf = io.BytesIO()
            make_icon(64).save(buf, "PNG")
            self.iconphoto(True, tk.PhotoImage(data=base64.b64encode(buf.getvalue())))
        except Exception:  # noqa: BLE001
            pass

        user = os.getenv("TAPO_USER") or self.cfg.get("user", "")
        self.user = tk.StringVar(value=user)
        self.pw = tk.StringVar(value=os.getenv("TAPO_PASS") or get_password(user))
        self.remember = tk.BooleanVar(value=bool(keyring) and self.cfg.get("remember", True))

        self.build_ui()
        self.build_schedules_tab()
        self.apply_theme()
        self.osd = BrightnessOSD(self)
        self.bind("<Configure>", self.on_configure)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(50, self.poll)
        self.after(REFRESH_MS, self.tick)

        self.start_tray()
        self.hk = HotkeyManager(self.on_hotkey) if IS_WIN else None
        self.register_shortcuts()
        self.refresh_shortcut_list()
        self.refresh_profile_list()
        threading.Thread(target=self.watch_instance, daemon=True).start()

        if background and self.tray:
            self.withdraw()
        if self.saved_hosts() and self.user.get() and self.pw.get():
            self.after(200, self.connect_saved)
        elif self.saved_hosts():
            self.set_msg("Saved devices found. Enter your password on the Account tab, then press 'Reconnect saved'.")
            self.nb.select(self.tab_acct)
        else:
            self.set_msg("Welcome! Enter your Tapo account on the Account tab, then Discover or Add device.")
            self.nb.select(self.tab_acct)

    # ------------------------------------------------------------ UI layout ----
    def build_ui(self):
        self.msg = ttk.Label(self, text="", padding=pxs(10, 8, 10, 0))
        self.msg.pack(fill="x")
        self.msg.bind("<Configure>", lambda e: self.msg.config(wraplength=max(200, e.width - 24)))

        nb = self.nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=px(8), pady=px(8))
        self.tab_dev, self.tab_sc, self.tab_prof = ttk.Frame(nb), ttk.Frame(nb), ttk.Frame(nb)
        self.tab_acct, self.tab_set, self.tab_sched = ttk.Frame(nb), ttk.Frame(nb), ttk.Frame(nb)
        for tab, title in ((self.tab_dev, "Devices"), (self.tab_sc, "Shortcuts"), (self.tab_sched, "Schedules"),
                           (self.tab_prof, "Profiles"), (self.tab_acct, "Account"), (self.tab_set, "Settings")):
            nb.add(tab, text=title)

        # Account
        acct = ttk.Frame(self.tab_acct, padding=px(16))
        acct.pack(fill="x")
        ttk.Label(acct, text="Tapo account", font=fnt(11, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(acct, style="Muted.TLabel", wraplength=px(480), justify="left",
                  text="The account you use in the Tapo app. It's needed to sign in to your devices "
                       "on your local network.").grid(row=1, column=0, columnspan=2, sticky="w", pady=pxs(2, 12))
        ttk.Label(acct, text="Email").grid(row=2, column=0, sticky="w", pady=px(4))
        ttk.Entry(acct, textvariable=self.user, width=36).grid(row=2, column=1, sticky="w", padx=px(8))
        ttk.Label(acct, text="Password").grid(row=3, column=0, sticky="w", pady=px(4))
        ttk.Entry(acct, textvariable=self.pw, show="•", width=36).grid(row=3, column=1, sticky="w", padx=px(8))
        chk = ttk.Checkbutton(acct, text="Remember password (Windows Credential Manager)", variable=self.remember)
        chk.grid(row=4, column=1, sticky="w", padx=px(8), pady=px(4))
        if not keyring:
            chk.state(["disabled"])
            self.remember.set(False)
        ttk.Button(acct, text="Save", command=self.save_account).grid(row=5, column=1, sticky="w", padx=px(8), pady=px(10))

        # Devices toolbar
        tools = ttk.Frame(self.tab_dev, padding=pxs(0, 6))
        tools.pack(fill="x")
        ttk.Button(tools, text="Discover", command=self.discover).pack(side="left")
        ttk.Button(tools, text="Add device…", command=self.open_add_devices).pack(side="left", padx=px(6))
        ttk.Button(tools, text="Reconnect saved", command=self.connect_saved).pack(side="left")
        self.view_btn = ttk.Button(tools, command=self.toggle_card_view)
        self.view_btn.pack(side="right")
        self.update_view_button()

        # Devices
        self.problems_box = ttk.LabelFrame(self.tab_dev, text="Found but not usable", padding=px(6))
        self.problems_lbl = ttk.Label(self.problems_box, justify="left", style="Warn.TLabel")
        self.problems_lbl.pack(fill="x")
        self.cards_wrap = ttk.Frame(self.tab_dev)
        self.cards_wrap.pack(fill="both", expand=True, pady=pxs(6, 0))
        canvas = self.card_canvas = tk.Canvas(self.cards_wrap, highlightthickness=0)
        self.drop_line = tk.Frame(canvas, height=3, bd=0)       # shown only while dragging a card
        sb = ttk.Scrollbar(self.cards_wrap, command=canvas.yview)
        self.card_area = ttk.Frame(canvas)
        self.card_area.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=self.card_area, anchor="nw")
        self.drop_line.lift()

        def on_resize(e):
            canvas.itemconfigure(win, width=e.width)
            self.problems_lbl.config(wraplength=max(200, e.width - 40))
            self.relayout_cards()

        canvas.bind("<Configure>", on_resize)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        # Shortcuts
        ttk.Label(self.tab_sc, padding=px(6), wraplength=px(540), justify="left", text=(
            "Global shortcuts work even when this window is hidden in the tray."
            if IS_WIN else "Global shortcuts need Windows.")).pack(anchor="w")
        cols = (("device", 190, "Device"), ("action", 140, "Action"),
                ("key", 120, "Shortcut"), ("status", 80, "Status"))
        self.sc_tree = ttk.Treeview(self.tab_sc, columns=[c[0] for c in cols], show="headings",
                                    height=12, selectmode="browse")
        for cid, w, title in cols:
            self.sc_tree.heading(cid, text=title)
            self.sc_tree.column(cid, width=px(w), anchor="w")
        self.sc_tree.pack(fill="both", expand=True, padx=px(6))
        self.sc_tree.bind("<Double-1>", self.on_shortcut_double)
        row = ttk.Frame(self.tab_sc, padding=px(6))
        row.pack(fill="x")
        ttk.Button(row, text="Add…", command=self.open_shortcut_dialog).pack(side="left")
        ttk.Button(row, text="Edit…", command=self.edit_shortcut_dialog).pack(side="left", padx=pxs(6, 0))
        ttk.Button(row, text="Test", command=self.test_shortcut).pack(side="left", padx=px(6))
        ttk.Button(row, text="Delete", command=self.delete_shortcut).pack(side="left")

        # Profiles
        ttk.Label(self.tab_prof, padding=px(6), wraplength=px(540), justify="left", text=(
            "A profile is a saved lighting look (brightness, white temperature or color) "
            "that a shortcut can apply to a bulb or light strip.")).pack(anchor="w")
        self.prof_list = tk.Listbox(self.tab_prof, height=12, exportselection=False)
        self.prof_list.pack(fill="both", expand=True, padx=px(6))
        row = ttk.Frame(self.tab_prof, padding=px(6))
        row.pack(fill="x")
        ttk.Button(row, text="New…", command=lambda: ProfileDialog(self)).pack(side="left")
        ttk.Button(row, text="Edit…", command=self.edit_profile).pack(side="left", padx=px(6))
        ttk.Button(row, text="Delete", command=self.delete_profile).pack(side="left")

        # Settings
        self.var_autostart = tk.BooleanVar(value=get_autostart())
        self.var_tray = tk.BooleanVar(value=self.settings["close_to_tray"])
        self.var_notify = tk.BooleanVar(value=self.settings["notify"])
        self.var_hk = tk.BooleanVar(value=self.settings["shortcuts_enabled"])
        self.var_theme = tk.StringVar(value=self.settings["theme"])
        ttk.Label(self.tab_set, text=f"Version {__version__}", style="Muted.TLabel").pack(
            side="bottom", anchor="w", padx=px(12), pady=px(8))
        box = ttk.Frame(self.tab_set, padding=px(12))
        box.pack(fill="x")
        look = ttk.LabelFrame(box, text="Appearance", padding=px(8))
        look.pack(fill="x", pady=pxs(0, 10))
        themes = ttk.Frame(look)
        themes.pack(fill="x")
        for label, val in (("System default", "system"), ("Light", "light"), ("Dark", "dark")):
            ttk.Radiobutton(themes, text=label, value=val, variable=self.var_theme,
                            command=self.on_settings).pack(side="left", padx=px(8))
        sc_row = ttk.Frame(look)
        sc_row.pack(fill="x", pady=(px(8), 0))
        ttk.Label(sc_row, text="Window scale").pack(side="left", padx=px(8))
        ttk.Button(sc_row, text="Reset", command=self.reset_scale).pack(side="right", padx=px(8))
        self.scale_var = tk.IntVar(value=clamp_scale(self.settings.get("ui_scale", 100)))
        self.scale_lbl = ttk.Label(sc_row, width=6, anchor="e", text=f"{self.scale_var.get()} %")
        self.scale_lbl.pack(side="right")
        self.scale_slider = tk.Scale(sc_row, from_=SCALE_MIN, to=SCALE_MAX, resolution=SCALE_STEP,
                                     orient="horizontal", showvalue=False, variable=self.scale_var,
                                     width=px(10), sliderlength=px(16), bd=1, highlightthickness=0,
                                     command=self.on_scale_move)
        self.scale_slider.pack(side="left", fill="x", expand=True)
        self.scale_slider.bind("<ButtonRelease-1>", self.on_scale_release)
        self.scale_slider.bind("<KeyRelease>", self.on_scale_key)
        ttk.Checkbutton(box, text="Start with Windows (hidden in the tray)",
                        variable=self.var_autostart, command=self.on_settings).pack(anchor="w", pady=px(3))
        ttk.Checkbutton(box, text="Close button (X) hides the window to the tray",
                        variable=self.var_tray, command=self.on_settings).pack(anchor="w", pady=px(3))
        ttk.Checkbutton(box, text="Show a notification when a shortcut runs",
                        variable=self.var_notify, command=self.on_settings).pack(anchor="w", pady=px(3))
        ttk.Checkbutton(box, text="Enable global keyboard shortcuts",
                        variable=self.var_hk, command=self.on_settings).pack(anchor="w", pady=px(3))
        if not pystray:
            ttk.Label(box, style="Warn.TLabel", text="Tray support is unavailable (pystray/Pillow missing).").pack(
                anchor="w", pady=px(6))

    def on_settings(self):
        self.settings.update(close_to_tray=self.var_tray.get(), notify=self.var_notify.get(),
                             shortcuts_enabled=self.var_hk.get(), theme=self.var_theme.get())
        self.apply_theme()
        set_autostart(self.var_autostart.get())
        self.register_shortcuts()
        self.refresh_shortcut_list()
        self.save_state()

    # ------------------------------------------------------------ window scale ----
    def apply_minsize(self):
        self.minsize(min(px(520), self.winfo_screenwidth()), min(px(560), max(300, self.winfo_screenheight() - 80)))

    def on_scale_move(self, value):
        try:
            self.scale_lbl.config(text=f"{clamp_scale(value)} %")
        except (AttributeError, tk.TclError):
            pass

    def on_scale_key(self, _e=None):
        if self._scale_job:
            self.after_cancel(self._scale_job)
        self._scale_job = self.after(500, self.on_scale_release)

    def on_scale_release(self, _e=None):
        if self._scale_job:
            self.after_cancel(self._scale_job)
            self._scale_job = None
        self.apply_scale(self.scale_var.get())

    def reset_scale(self):
        self.scale_var.set(100)
        self.on_scale_move(100)
        self.apply_scale(100)

    def apply_scale(self, percent):
        """Make the whole UI `percent` % of its normal size (called when the slider is released)."""
        pct = clamp_scale(percent)
        old, new = UI["user"], pct / 100
        self.settings["ui_scale"] = pct
        if abs(new - old) < 1e-9:
            self.save_state()
            return
        UI["user"] = new
        self.card_drag_cancel()
        scale_fonts(self)
        self.apply_minsize()
        try:
            if self.state() == "normal":
                parsed = parse_geometry(self.geometry())
                if parsed:
                    w, h, x, y = parsed
                    vx, vy, vw, vh = virtual_screen(self)
                    w = min(int(round(w * new / old)), vw)
                    h = min(int(round(h * new / old)), max(300, vh - 60))
                    x = max(vx, min(x, vx + vw - w))
                    y = max(vy, min(y, vy + vh - h - 40))
                    self.geometry(f"{w}x{h}+{x}+{y}")
        except tk.TclError:
            pass
        self.save_state()
        self.after_idle(self.rebuild_ui)

    def rebuild_ui(self):
        """Recreate every tab and card: paddings and pixel sizes are fixed when a widget is made."""
        self.update_idletasks()                     # let pending after_idle callbacks of the old widgets run
        try:
            tab_index = self.nb.index(self.nb.select())
        except tk.TclError:
            tab_index = 0
        text = self.msg.cget("text")
        problems = self.problems_lbl.cget("text") if self.problems_box.winfo_manager() else ""
        timer_value = self.timer_min.get()
        sched_choice = self.sched_dev.get()
        pairs = [(host, [(c.root_dev, c.dev) for c in group]) for host, group in self.cards.items()]
        self.card_drag_cancel()
        self.cards = {}                             # the old cards die with the notebook
        self.msg.destroy()
        self.nb.destroy()
        self.build_ui()
        self.build_schedules_tab()
        self.timer_min.set(timer_value)
        for host, group in pairs:
            self.cards[host] = [DeviceCard(self.card_area, self, r, d) for r, d in group]
            if self.fails.get(host, 0) > 0:
                for card in self.cards[host]:
                    card.set_offline(True)
        self.repack_cards()
        self.apply_theme()
        self.msg.config(text=text)
        self.show_problems(problems.split("\n") if problems else [])
        self.refresh_shortcut_list()
        self.refresh_profile_list()
        self.sched_fill_devices()
        if sched_choice in list(self.sched_dev["values"]):
            self.sched_dev.set(sched_choice)
        try:
            self.nb.select(self.nb.tabs()[tab_index])
        except (tk.TclError, IndexError):
            pass
        try:
            self.osd.destroy()
        except tk.TclError:
            pass
        self.osd = BrightnessOSD(self)
        self.refresh_tray()

    # ------------------------------------------------------------------ theme ----
    def effective_theme(self):
        mode = self.settings.get("theme", "system")
        return system_theme() if mode == "system" else mode

    def check_system_theme(self):
        if self.settings.get("theme") == "system" and system_theme() != self.pal_name:
            self.apply_theme()

    def apply_theme(self):
        self.pal_name = self.effective_theme()
        p = self.pal = PALETTES[self.pal_name]
        st = self.style
        st.theme_use("clam")
        st.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["field"],
                     bordercolor=p["border"], troughcolor=p["field"], selectbackground=p["sel"],
                     selectforeground=p["fg"], insertcolor=p["fg"], lightcolor=p["bg"],
                     darkcolor=p["bg"], focuscolor=p["bg"])
        st.map(".", foreground=[("disabled", p["mute"])])
        st.configure("TButton", background=p["btn"], padding=pxs(10, 4))
        st.map("TButton", background=[("pressed", p["border"]), ("active", p["sel"])])
        for name in ("TCheckbutton", "TRadiobutton"):
            st.configure(name, background=p["bg"], indicatorbackground=p["field"],
                         indicatorforeground=p["fg"], indicatorsize=px(10),
                         indicatormargin=pxs(0, 2, 4, 2))
            st.map(name, background=[("active", p["bg"])],
                   indicatorbackground=[("pressed", p["btn"]), ("!pressed", p["field"])])
        st.configure("TEntry", fieldbackground=p["field"], foreground=p["fg"])
        st.configure("TSpinbox", fieldbackground=p["field"], foreground=p["fg"], background=p["btn"],
                     arrowcolor=p["fg"], arrowsize=px(14))
        st.configure("TCombobox", fieldbackground=p["field"], background=p["btn"],
                     foreground=p["fg"], arrowcolor=p["fg"], arrowsize=px(14))
        st.map("TCombobox", fieldbackground=[("readonly", p["field"])],
               foreground=[("readonly", p["fg"])], selectbackground=[("readonly", p["field"])],
               selectforeground=[("readonly", p["fg"])])
        st.configure("TNotebook", background=p["bg"], bordercolor=p["border"])
        st.configure("TNotebook.Tab", background=p["btn"], foreground=p["fg"], padding=pxs(14, 5))
        st.map("TNotebook.Tab", background=[("selected", p["bg"])],
               foreground=[("selected", p["fg"])])
        st.configure("TLabelframe", background=p["bg"], bordercolor=p["border"])
        st.configure("TLabelframe.Label", background=p["bg"], foreground=p["fg"])
        st.configure("TScrollbar", background=p["btn"], troughcolor=p["bg"], arrowcolor=p["fg"],
                     bordercolor=p["border"], arrowsize=px(14))
        st.configure("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["fg"],
                     rowheight=px(20))
        st.map("Treeview", background=[("selected", p["sel"])], foreground=[("selected", p["fg"])])
        st.configure("Treeview.Heading", background=p["btn"], foreground=p["fg"])
        for style_name, colour in (("Muted", "mute"), ("Warn", "warn"), ("Ok", "ok"), ("Bad", "bad")):
            st.configure(f"{style_name}.TLabel", foreground=p[colour])
        self.option_add("*TCombobox*Listbox.background", p["field"])
        self.option_add("*TCombobox*Listbox.foreground", p["fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", p["sel"])
        self.option_add("*TCombobox*Listbox.selectForeground", p["fg"])
        self.restyle(self)
        set_dark_titlebar(self, self.pal_name == "dark")
        for cards in self.cards.values():
            for card in cards:
                card.refresh()

    def restyle(self, widget):
        """Colour the classic-Tk widgets (ttk ones follow the style automatically)."""
        p, cls = self.pal, widget.winfo_class()
        try:
            if isinstance(widget, DeviceCard):
                widget.configure(bg=p["bg"], highlightbackground=p["border"], highlightcolor=p["border"])
            elif cls in ("Tk", "Toplevel", "Canvas"):
                widget.configure(bg=p["bg"])
            elif cls == "Scale":
                widget.configure(bg=p["bg"], fg=p["fg"], troughcolor=p["field"],
                                 highlightbackground=p["bg"], activebackground=p["btn"])
            elif cls == "Text":
                widget.configure(bg=p["field"], fg=p["fg"], insertbackground=p["fg"],
                                 selectbackground=p["sel"], selectforeground=p["fg"], relief="flat",
                                 highlightthickness=1, highlightbackground=p["border"],
                                 highlightcolor=p["accent"])
            elif cls == "Listbox":
                widget.configure(bg=p["field"], fg=p["fg"], selectbackground=p["sel"],
                                 selectforeground=p["fg"], highlightbackground=p["border"],
                                 highlightcolor=p["accent"])
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self.restyle(child)
        if cls == "Toplevel":
            set_dark_titlebar(widget, self.pal_name == "dark")

    # ----------------------------------------------------------- window size ----
    def restore_geometry(self):
        w = self.cfg.get("window", {})
        self.apply_minsize()
        try:
            width, height = int(w.get("w", 620)), int(w.get("h", 780))
        except (TypeError, ValueError):
            width, height = 620, 780
        geom = f"{width}x{height}"
        x, y = w.get("x"), w.get("y")
        if isinstance(x, int) and isinstance(y, int):
            vx, vy, vw, vh = virtual_screen(self)
            if vx <= x + 60 < vx + vw and vy <= y + 20 < vy + vh:   # still on a connected monitor
                geom += "%+d%+d" % (x, y)
        self.geometry(geom)
        if w.get("zoomed"):
            try:
                self.state("zoomed")
            except tk.TclError:
                pass

    def on_configure(self, event):
        if event.widget is self:
            if self._geo_job:
                self.after_cancel(self._geo_job)
            self._geo_job = self.after(600, self.remember_geometry)

    def remember_geometry(self):
        self._geo_job = None
        try:
            state = self.state()
            if state == "zoomed":
                self.cfg.setdefault("window", {})["zoomed"] = True
            elif state == "normal":
                parsed = parse_geometry(self.geometry())
                if parsed:
                    w, h, x, y = parsed
                    self.cfg["window"] = {"w": w, "h": h, "x": x, "y": y, "zoomed": False}
            else:
                return
            save_config(self.cfg)
        except tk.TclError:
            pass

    # ------------------------------------------------------------- plumbing ----
    def poll(self):
        try:
            while True:
                cb, res, err = self.runner.results.get_nowait()
                cb(res, err)
        except queue.Empty:
            pass
        self.after(50, self.poll)

    def post(self, fn):
        """Run fn on the Tk thread (safe to call from any thread)."""
        self.runner.results.put((lambda _r, _e: fn(), None, None))

    def set_msg(self, text):
        self.msg.config(text=text)

    def show_problems(self, problems):
        if problems:
            self.problems_lbl.config(text="\n".join(problems))
            self.problems_box.pack(fill="x", before=self.cards_wrap)
        else:
            self.problems_box.pack_forget()

    def creds(self):
        return Credentials(self.user.get(), self.pw.get()) if self.user.get() else None

    def save_state(self):
        self.cfg.update(user=self.user.get(), remember=self.remember.get(), profiles=self.profiles,
                        shortcuts=self.shortcuts, settings=self.settings,
                        priority=sorted(self.priority), locked=sorted(self.locked))
        self.cfg["known"] = self.known
        self.cfg["card_order"] = self.card_order
        self.cfg["collapsed"] = sorted(self.collapsed)
        self.cfg["app_version"] = __version__
        save_config(self.cfg)

    def persist(self):
        self.save_state()
        if self.remember.get():
            set_password(self.user.get(), self.pw.get())
        else:
            delete_password(self.user.get())

    # ----------------------------------------------------------- tray/window ----
    def start_tray(self):
        if not (pystray and Image):
            return
        try:
            self.tray = pystray.Icon(APP, make_icon(64), "Tapo Desktop", self.build_tray_menu())
            hook_balloon_click(self.tray, lambda: self.post(self.show_window))   # click a notification = open
            self.tray.run_detached()
        except Exception:  # noqa: BLE001
            self.tray = None

    def build_tray_menu(self):
        def checked_fn(card):
            return lambda item: bool(card.dev.is_on)

        def toggle_fn(card):
            return lambda icon, item: self.post(card.toggle)

        def enabled_fn(card):
            return lambda item: not self.is_locked(self.device_key(card.root_dev, card.dev))

        items = [pystray.MenuItem("Open Tapo Desktop", lambda icon, item: self.post(self.show_window),
                                  default=True)]
        toggles = [pystray.MenuItem(card.dev.alias.replace("&", "&&"), toggle_fn(card),
                                    checked=checked_fn(card), enabled=enabled_fn(card))
                   for card in self.ordered_cards()]
        if toggles:
            items += [pystray.Menu.SEPARATOR, *toggles]
        items += [pystray.Menu.SEPARATOR, pystray.MenuItem("Quit", lambda icon, item: self.post(self.quit_app))]
        return pystray.Menu(*items)

    def refresh_tray(self):
        if self.tray:
            try:
                self.tray.menu = self.build_tray_menu()
                self.tray.update_menu()
            except Exception:  # noqa: BLE001
                pass

    def notify(self, title, text):
        if self.tray and self.settings["notify"]:
            try:
                self.tray.notify(text, title)
            except Exception:  # noqa: BLE001
                pass

    def show_window(self):
        self.deiconify()
        self.state("normal")
        self.lift()
        self.attributes("-topmost", True)
        self.after(250, lambda: self.attributes("-topmost", False))
        self.focus_force()

    def watch_instance(self):
        while not self.quitting:
            if self.inst.wait(500):
                self.post(self.show_window)

    def on_close(self):
        self.remember_geometry()
        if self.tray and self.settings["close_to_tray"]:
            self.withdraw()
            if not self.cfg.get("tray_hint_shown"):
                self.cfg["tray_hint_shown"] = True
                save_config(self.cfg)
                self.notify("Tapo Desktop", "Still running in the tray. Right-click the icon to quit.")
        else:
            self.quit_app()

    def quit_app(self):
        if self.quitting:
            return
        self.quitting = True
        self.remember_geometry()
        if self.hk:
            for sc in self.shortcuts:
                self.hk.unregister(sc["id"])
            self.hk.stop()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:  # noqa: BLE001
                pass

        async def bye():
            for d in self.roots.values():
                try:
                    await d.disconnect()
                except Exception:  # noqa: BLE001
                    pass

        self.runner.run(bye(), lambda *_: self.destroy())
        self.after(1500, self.destroy)

    # ----------------------------------------------------------- connections ----
    def require_creds(self):
        if self.user.get() and self.pw.get():
            return True
        self.nb.select(self.tab_acct)
        self.set_msg("Enter your Tapo email and password here first.")
        return False

    def save_account(self):
        self.persist()
        self.set_msg("Account saved.")

    def discover(self):
        if not self.require_creds():
            return
        if self.scanning:
            return
        self.scanning = True
        self.set_msg("Scanning the network …")

        def progress(text):
            self.post(lambda: self.set_msg(text))

        def done(res, err):
            self.scanning = False
            self.on_found(res, err, scanned=True)

        self.runner.run(discover_job(self.creds(), set(self.roots), progress), done)

    def open_add_devices(self):
        if self.require_creds():
            AddDevicesDialog(self)

    def add_hosts(self, hosts):
        new = [h for h in hosts if h not in self.roots]
        if not new:
            self.set_msg("Those devices are already added.")
            return
        self.set_msg(f"Connecting to {len(new)} device(s)…")
        self.runner.run(connect_hosts_job(new, self.creds()), self.on_found)

    def saved_hosts(self):
        """Last known address of every saved device (plus any not yet identified), minus connected ones."""
        hosts = [i["host"] for i in self.known.values()] + list(self.cfg.get("hosts", []))
        return [h for h in dict.fromkeys(hosts) if h not in self.roots]

    def connect_saved(self):
        if not self.require_creds():
            return
        hosts = self.saved_hosts()
        if not hosts:
            self.set_msg("No saved devices to connect.")
            return
        self.set_msg(f"Connecting to {len(hosts)} saved device(s)…")
        expected = {i["host"]: did for did, i in self.known.items()}

        def done(res, err):
            if not err:
                devs, problems = res
                keep = []
                for d in devs:
                    owner = expected.get(d.host)
                    if owner and d.device_id != owner and d.device_id not in self.known:
                        self.runner.run(d.disconnect(), lambda *_: None)   # a stranger took the old address
                    else:
                        keep.append(d)
                res = (keep, problems)
            self.on_found(res, err)
            self.maybe_relocate(force=True)     # look for any saved device that didn't answer

        self.runner.run(connect_hosts_job(hosts, self.creds()), done)

    # ------------------------------------------------- stable device identity ----
    def register_device(self, d):
        """Remember a connected device by its permanent id, and move anything that was
        keyed by its IP address (older versions) over to the id."""
        try:
            mac = d.mac
        except Exception:  # noqa: BLE001
            mac = ""
        self.known[d.device_id] = {"host": d.host, "mac": mac, "name": d.alias}
        self.cfg["hosts"] = [h for h in self.cfg.get("hosts", []) if h != d.host]
        for bucket in (self.priority, self.locked):
            for key in list(bucket):
                if key == d.host:
                    bucket.discard(key)
                    bucket.add(d.device_id)
                elif key.startswith(d.host + "#"):
                    bucket.discard(key)
                    bucket.add(key.split("#", 1)[1])
        for sc in self.shortcuts:
            if "device" not in sc and sc.get("host") == d.host:
                sc["device"] = sc.get("child") or d.device_id

    def lost_devices(self):
        """Saved devices that aren't connected, or have stopped answering."""
        connected = {r.device_id: h for h, r in self.roots.items()}
        return {did: info for did, info in self.known.items()
                if did not in connected or self.fails.get(connected[did], 0) >= LOST_AFTER}

    def maybe_relocate(self, force=False):
        if self.relocating or self.scanning or not (self.user.get() and self.pw.get()):
            return
        lost = self.lost_devices()
        now = time.monotonic()
        if not lost or (not force and now - self.last_relocate < self.relocate_wait):
            return
        self.relocating, self.last_relocate = True, now
        self.set_msg("Looking for " + ", ".join(i.get("name", "a device") for i in lost.values()) + " …")
        healthy = {h for h in self.roots if self.fails.get(h, 0) < LOST_AFTER}

        def progress(text):
            self.post(lambda: self.set_msg(text))

        def done(res, err):
            self.relocating = False
            self.on_relocated(res, err, lost)

        self.runner.run(relocate_job(self.creds(), lost, healthy, progress), done)

    def on_relocated(self, devs, err, lost):
        if err:
            self.set_msg(f"Couldn't search the network: {err}")
            return
        moved = []
        for d in list(devs):
            old = next((h for h, r in self.roots.items() if r.device_id == d.device_id), None)
            if old == d.host:        # same address after all: it was just slow, it recovers by itself
                devs.remove(d)
                self.runner.run(d.disconnect(), lambda *_: None)
                continue
            moved.append((d.alias, self.known.get(d.device_id, {}).get("host") or old or "?", d.host))
        if devs:
            self.on_found((devs, []), None, keep_problems=True)
        if moved:
            self.relocate_wait = RELOCATE_MIN_WAIT
            text = "; ".join(f"{name} moved from {a} to {b} - reconnected" for name, a, b in moved)
            self.set_msg(text)
            self.notify("Tapo Desktop", text)
        else:
            self.relocate_wait = min(self.relocate_wait * 2, RELOCATE_MAX_WAIT)
            names = ", ".join(i.get("name", "a device") for i in lost.values())
            self.set_msg(f"Can't find {names} on the network right now. I'll keep looking.")

    def on_found(self, result, err, scanned=False, keep_problems=False):
        if err:
            self.set_msg(f"Error: {err}")
            return
        devs, problems = result
        added = 0
        for d in devs:
            if d.host in self.roots:
                self.runner.run(d.disconnect(), lambda *_: None)
                continue
            moved_from = next((h for h, r in self.roots.items() if r.device_id == d.device_id), None)
            if moved_from:                    # same device, new address: swap the old connection out
                self.drop_connection(moved_from)
            self.register_device(d)
            self.roots[d.host] = d
            self.cards[d.host] = []
            for target in (d.children or [d]):
                card = DeviceCard(self.card_area, self, d, target)
                self.cards[d.host].append(card)
                key = self.device_key(d, target)
                if key not in self.card_order:          # never placed before: goes to the end
                    self.card_order.append(key)
            added += 1
        if added:
            self.repack_cards()
        if not keep_problems:
            self.show_problems(problems)
        self.persist()
        self.refresh_tray()
        parts = [f"Added {added} device(s)." if added else "No new devices."]
        if problems:
            parts.append(f"{len(problems)} could not be used (see below).")
        if scanned and not added:
            parts.append("Make sure your devices are on, connected to the same network as this PC, and that "
                         "Windows Firewall allows Tapo Desktop on private networks. Or use 'Add device…' with the "
                         "IP address from the Tapo app.")
        self.set_msg(" ".join(parts))

    def drop_connection(self, host):
        """Close and hide a device's connection but keep everything saved about it."""
        self.card_drag_cancel()
        for card in self.cards.pop(host, []):
            card.destroy()
        dev = self.roots.pop(host, None)
        self.inflight.discard(host)
        self.fails.pop(host, None)
        if dev:
            self.runner.run(dev.disconnect(), lambda *_: None)
        return dev

    def forget_device(self, host):
        keys = [self.device_key(c.root_dev, c.dev) for c in self.cards.get(host, [])]
        dev = self.drop_connection(host)
        self.collapsed.difference_update(keys)
        if dev:
            self.known.pop(dev.device_id, None)
        self.cfg["hosts"] = [h for h in self.cfg.get("hosts", []) if h != host]
        self.save_state()
        self.refresh_tray()
        self.set_msg(f"Forgot {dev.alias if dev else host}.")

    def tick(self):
        self.check_system_theme()
        for host, dev in list(self.roots.items()):
            if host in self.inflight:
                continue
            self.inflight.add(host)

            def done(_res, err, h=host):
                self.inflight.discard(h)
                if h not in self.roots:         # forgotten or moved while the refresh was running
                    return
                self.fails[h] = self.fails.get(h, 0) + 1 if err else 0
                for card in self.cards.get(h, []):
                    card.set_offline(err)
                    if not err:
                        card.refresh()
                self.refresh_tray()
                if err and self.fails[h] >= LOST_AFTER:
                    self.maybe_relocate()

            self.runner.run(dev.update(), done)
        self.after(REFRESH_MS, self.tick)


    # -------------------------------------------------------------- card order ----
    def ordered_cards(self):
        """All device cards in the user's order (Devices tab, tray, shortcut and schedule lists)."""
        rank = {key: i for i, key in enumerate(self.card_order)}
        cards = [card for group in self.cards.values() for card in group]
        return sorted(cards, key=lambda c: rank.get(self.device_key(c.root_dev, c.dev), len(rank)))

    def card_columns(self):
        """1 in list view; in grid view as many columns as fit at the minimum card width."""
        if self.settings.get("card_view") != "grid":
            return 1
        return max(1, self.card_canvas.winfo_width() // px(CARD_MIN_W))

    def repack_cards(self):
        """(Re)place every card in the card area's grid, in the user's order."""
        self.card_drag_cancel()
        cards = self.ordered_cards()
        cols = self.card_columns()
        area = self.card_area
        for card in cards:
            card.grid_forget()
        for c in range(max(cols, self.card_cols)):
            area.columnconfigure(c, weight=1 if c < cols else 0, uniform="card" if c < cols else "")
        for i, card in enumerate(cards):
            card.grid(row=i // cols, column=i % cols, sticky="new", padx=px(2), pady=px(2))
        self.card_cols = cols

    def relayout_cards(self):
        """Canvas was resized: re-flow the grid only when the number of columns changes."""
        if self.settings.get("card_view") == "grid" and self.card_columns() != self.card_cols:
            self.repack_cards()

    def update_view_button(self):
        self.view_btn.config(text="List view" if self.settings.get("card_view") == "grid" else "Grid view")

    def toggle_card_view(self):
        self.settings["card_view"] = "list" if self.settings.get("card_view") == "grid" else "grid"
        self.update_view_button()
        self.repack_cards()
        self.save_state()

    def move_card(self, key, index):
        """Move a card so it lands before the card now at position `index` (len = the end).
        Saved keys of devices that aren't connected stay in the list. True if anything moved."""
        shown = [self.device_key(c.root_dev, c.dev) for c in self.ordered_cards()]
        if key not in shown:
            return False
        old = shown.index(key)
        if index > old:
            index -= 1
        others = [k for k in shown if k != key]
        index = max(0, min(index, len(others)))
        if index == old:
            return False
        order = [k for k in self.card_order if k != key]
        order += [k for k in others if k not in order]
        if index < len(others):
            pos = order.index(others[index])
        else:
            pos = order.index(others[-1]) + 1
        order.insert(pos, key)
        self.card_order = order
        return True

    def card_drag_start(self, card, grip, x_root, y_root):
        self.card_drag_cancel()
        grip.focus_set()                          # so Esc reaches the grip
        self.card_drag = {"card": card, "sx": x_root, "sy": y_root, "x": x_root, "y": y_root,
                          "moved": False, "job": None, "t0": time.monotonic()}
        self.card_drag["job"] = self.after(40, self.card_autoscroll)

    def card_drag_move(self, x_root, y_root):
        drag = self.card_drag
        if not drag:
            return
        drag["x"], drag["y"] = x_root, y_root
        if max(abs(x_root - drag["sx"]), abs(y_root - drag["sy"])) > 4:
            drag["moved"] = True
        if drag["moved"]:
            self.card_show_line()

    def card_drop_target(self, x_root, y_root):
        """Where a dragged card would land: (index, reference card, after_reference).
        List view: by vertical position. Grid view: the card nearest to the pointer, before it when the
        pointer is on its left half, after it on its right half."""
        cards = self.ordered_cards()
        if not cards:
            return 0, None, False
        if self.card_cols <= 1:
            for i, card in enumerate(cards):
                if y_root < card.winfo_rooty() + card.winfo_height() / 2:
                    return i, card, False
            return len(cards), cards[-1], True
        best, best_d = 0, None
        for i, card in enumerate(cards):
            left, top = card.winfo_rootx(), card.winfo_rooty()
            dx = max(left - x_root, 0, x_root - (left + card.winfo_width()))
            dy = max(top - y_root, 0, y_root - (top + card.winfo_height()))
            d = dx * dx + dy * dy
            if best_d is None or d < best_d:
                best, best_d = i, d
        ref = cards[best]
        after = x_root >= ref.winfo_rootx() + ref.winfo_width() / 2
        return best + (1 if after else 0), ref, after

    def card_show_line(self):
        canvas = self.card_canvas
        _index, ref, after = self.card_drop_target(self.card_drag["x"], self.card_drag["y"])
        if ref is None:
            return
        self.drop_line.configure(bg=self.pal["accent"])
        self.drop_line.place_forget()
        if self.card_cols <= 1:                   # horizontal bar between rows
            y = ref.winfo_rooty() + (ref.winfo_height() + 1 if after else -4)
            y = max(0, min(y - canvas.winfo_rooty(), canvas.winfo_height() - 3))
            self.drop_line.place(x=0, y=y, relwidth=1, height=3)
        else:                                     # vertical bar beside the reference card
            x = ref.winfo_rootx() + (ref.winfo_width() + 1 if after else -4) - canvas.winfo_rootx()
            x = max(0, min(x, canvas.winfo_width() - 3))
            top = ref.winfo_rooty() - canvas.winfo_rooty()
            bottom = min(canvas.winfo_height(), top + ref.winfo_height())
            top = max(0, top)
            self.drop_line.place(x=x, y=top, width=3, height=max(8, bottom - top))
        self.drop_line.lift()

    def card_autoscroll(self):
        """While dragging, scroll the list when the pointer is near (or past) its top or bottom."""
        drag = self.card_drag
        if not drag:
            return
        canvas = self.card_canvas
        if drag["moved"]:
            y, height, edge = drag["y"] - canvas.winfo_rooty(), canvas.winfo_height(), px(36)
            step = -px(14) if y < edge else (px(14) if y > height - edge else 0)
            first, last = canvas.yview()
            total = self.card_area.winfo_height()
            if total > 0 and ((step < 0 and first > 0) or (step > 0 and last < 1)):
                canvas.yview_moveto(max(0.0, first + step / total))
                canvas.update_idletasks()
                if self.card_drag is not drag:
                    return
                self.card_show_line()
        drag["job"] = self.after(40, self.card_autoscroll)

    def card_drag_cancel(self):
        drag, self.card_drag = self.card_drag, None
        if drag:
            if drag["job"]:
                self.after_cancel(drag["job"])
            self.drop_line.place_forget()

    def card_drag_finish(self, x_root, y_root):
        drag = self.card_drag
        if not drag:                              # cancelled with Esc, or the list changed
            return
        index = self.card_drop_target(x_root, y_root)[0] if drag["moved"] else None
        click = not drag["moved"] and time.monotonic() - drag["t0"] < 0.6     # a click, not a drag
        self.card_drag_cancel()
        card = drag["card"]
        if click:
            self.toggle_collapsed(card)
            return
        if index is not None and self.move_card(self.device_key(card.root_dev, card.dev), index):
            self.repack_cards()
            self.refresh_tray()
            self.save_state()

    def open_rename(self, card):
        if card.winfo_exists():
            RenameDialog(self, card)

    def rename_device(self, card, new):
        key = self.device_key(card.root_dev, card.dev)
        if key in self.renaming:
            return
        self.renaming.add(key)
        old = card.dev.alias
        self.set_msg(f"Renaming {old} …")

        def done(_res, err):
            self.renaming.discard(key)
            if err:
                text = f"Couldn't rename {old}: {err}"
                self.set_msg(text)
                messagebox.showerror("Rename device", text)
                return
            alias = card.dev.alias
            for c in self.cards_for(key):
                c.fit_name()
            if key in self.known:
                self.known[key]["name"] = alias
            for sc in self.shortcuts:
                if sc.get("device") == key:
                    sc["device_name"] = f"{alias} ({card.dev.model})"
            self.refresh_shortcut_list()
            self.refresh_tray()
            self.save_state()
            self.set_msg(f"Renamed {old} to {alias}.")

        self.runner.run(rename_job(card.root_dev, card.dev, new), done)

    def toggle_collapsed(self, card):
        key = self.device_key(card.root_dev, card.dev)
        (self.collapsed.discard if key in self.collapsed else self.collapsed.add)(key)
        card.set_collapsed(key in self.collapsed)
        self.save_state()

    # --------------------------------------------------------- priority devices ----
    def device_key(self, root, target):
        """Stable id for a device (an outlet of a power strip gets its own key)."""
        return target.device_id

    def cards_for(self, key):
        return [card for host, cards in self.cards.items() for card in cards
                if self.device_key(self.roots[host], card.dev) == key]

    def set_priority(self, key, on):
        (self.priority.add if on else self.priority.discard)(key)
        for card in self.cards_for(key):
            card.prio_var.set(on)
        self.save_state()

    def is_locked(self, key):
        return key in self.locked

    def set_locked(self, key, on):
        """'Disable toggling': the device's power can't be changed from the app at all."""
        (self.locked.add if on else self.locked.discard)(key)
        for card in self.cards_for(key):
            card.lock_var.set(on)
            card.refresh()
        self.refresh_tray()
        self.save_state()

    def confirm_risky(self, key, name, verb, proceed):
        """Run proceed() right away, or after the user confirms if the device is a priority one."""
        if key not in self.priority:
            proceed()
            return
        if key in self.confirming:        # a prompt for this device is already open
            return
        self.confirming.add(key)
        ConfirmDialog(self, f"You are about to {verb} {name}, do you wish to continue?",
                      proceed, lambda: self.confirming.discard(key))

    # ------------------------------------------------------------- schedules ----
    def build_schedules_tab(self):
        tab = self.tab_sched
        top = ttk.Frame(tab, padding=pxs(6, 8))
        top.pack(fill="x")
        ttk.Label(top, text="Device").pack(side="left")
        self.sched_dev = ttk.Combobox(top, state="readonly", width=32)
        self.sched_dev.pack(side="left", padx=px(6))
        self.sched_dev.bind("<<ComboboxSelected>>", lambda _e: self.sched_refresh())
        ttk.Button(top, text="Refresh", command=self.sched_refresh).pack(side="left")
        ttk.Label(tab, style="Muted.TLabel", wraplength=px(540), justify="left", padding=pxs(8, 0), text=(
            "These rules are stored on the device itself, so they keep running when this PC is off. "
            "Rules made in the Tapo app show up here too.")).pack(anchor="w")
        self.sched_master = tk.BooleanVar(value=False)
        ttk.Checkbutton(tab, text="Schedules are active on this device", variable=self.sched_master,
                        command=self.sched_toggle_master).pack(anchor="w", padx=px(8), pady=pxs(6, 0))
        self.sched_info = ttk.Label(tab, text="", style="Muted.TLabel", wraplength=px(540), justify="left",
                                    padding=pxs(8, 2))
        self.sched_info.pack(anchor="w")
        cols = (("on", 40, "On"), ("when", 230, "When"), ("days", 90, "Repeat"), ("action", 190, "Action"))
        self.sched_tree = ttk.Treeview(tab, columns=[c[0] for c in cols], show="headings", height=7,
                                       selectmode="browse")
        for cid, w, title in cols:
            self.sched_tree.heading(cid, text=title)
            self.sched_tree.column(cid, width=px(w), anchor="w")
        self.sched_tree.pack(fill="both", expand=True, padx=px(6))
        self.sched_tree.bind("<Double-1>", lambda _e: self.sched_edit())
        row = ttk.Frame(tab, padding=pxs(6, 6))
        row.pack(fill="x")
        for text, cmd in (("Add…", self.sched_add), ("Edit…", self.sched_edit),
                          ("Enable / disable", self.sched_toggle_rule), ("Delete", self.sched_delete)):
            ttk.Button(row, text=text, command=cmd).pack(side="left", padx=pxs(0, 6))
        ttk.Button(row, text="Restore…", command=self.sched_restore).pack(side="right")
        ttk.Button(row, text="Back up", command=self.sched_backup).pack(side="right", padx=px(6))

        box = ttk.LabelFrame(tab, text="Timer - one per device", padding=px(8))
        box.pack(fill="x", padx=px(6), pady=pxs(0, 6))
        self.timer_min = tk.StringVar(value="30")
        ttk.Label(box, text="In").grid(row=0, column=0)
        ttk.Spinbox(box, from_=1, to=1440, width=6, textvariable=self.timer_min).grid(row=0, column=1, padx=px(4))
        ttk.Label(box, text="minutes:").grid(row=0, column=2)
        self.timer_action = ttk.Combobox(box, state="readonly", values=["Turn off", "Turn on"], width=10)
        self.timer_action.current(0)
        self.timer_action.grid(row=0, column=3, padx=px(6))
        ttk.Button(box, text="Start", command=self.sched_timer_start).grid(row=0, column=4, padx=pxs(0, 6))
        ttk.Button(box, text="Cancel timer", command=self.sched_timer_cancel).grid(row=0, column=5)
        self.timer_lbl = ttk.Label(box, text="", style="Muted.TLabel")
        self.timer_lbl.grid(row=1, column=0, columnspan=6, sticky="w", pady=pxs(6, 0))
        self.nb.bind("<<NotebookTabChanged>>", self.on_tab_changed)

    def on_tab_changed(self, _e):
        if self.nb.select() == str(self.tab_sched):
            self.sched_fill_devices()
            self.sched_refresh()

    def device_now(self, root):
        """The device's own clock (its time zone decides when rules fire)."""
        try:
            return root.time.replace(tzinfo=None)
        except Exception:  # noqa: BLE001
            return datetime.now()

    def sched_fill_devices(self):
        roots = list(dict.fromkeys(c.root_dev for c in self.ordered_cards() if not c.root_dev.children))
        labels = [f"{r.alias} ({r.model})" for r in roots]
        labels = [f"{lab} - {r.host}" if labels.count(lab) > 1 else lab for lab, r in zip(labels, roots)]
        current = self.sched_dev.get()
        self.sched_dev["values"] = labels
        if current in labels:
            self.sched_dev.current(labels.index(current))
        elif labels:
            self.sched_dev.current(0)
        else:
            self.sched_dev.set("")
        self._sched_roots = roots

    def sched_root(self):
        i = self.sched_dev.current()
        return self._sched_roots[i] if 0 <= i < len(self._sched_roots) else None

    def sched_clear(self, text):
        self.sched_data = None
        self.sched_tree.delete(*self.sched_tree.get_children())
        self.sched_master.set(False)
        self.sched_info.config(text=text)
        self.timer_lbl.config(text="")

    def sched_refresh(self):
        root = self.sched_root()
        if not root:
            self.sched_clear("Connect a device first (Devices tab).")
            return
        comps = getattr(root, "_components", None)
        if isinstance(comps, dict) and "schedule" not in comps:
            self.sched_clear(f"{root.alias} doesn't report schedule support.")
            return
        self.sched_run(root, sched_read(root), quiet=True)

    def sched_run(self, root, coro, quiet=False):
        """Run a device operation in the background; returns False if one is already running."""
        if self.sched_busy:
            coro.close()
            self.set_msg("Another schedule operation is still running.")
            return False
        self.sched_busy = True
        self.sched_info.config(text="Working …")

        def done(res, err):
            self.sched_busy = False
            if err:
                text = f"{root.alias}: {err}"
                self.set_msg(text)
                self.sched_info.config(text="")
                if not quiet:
                    messagebox.showerror("Schedules", f"{text}\n\nA backup of the previous rules is in:\n{backup_dir()}")
                return
            state, notes = res if isinstance(res, tuple) else (res, [])
            if self.sched_root() is root:
                self.sched_show(root, state)
            if notes:
                messagebox.showinfo("Schedules", "\n\n".join(notes))

        self.runner.run(coro, done)
        return True

    def sched_show(self, root, state):
        self.sched_data = {"root": root, "state": state}
        self.sched_tree.delete(*self.sched_tree.get_children())
        for r in state["rules"]:
            self.sched_tree.insert("", "end", iid=str(r.get("id")), values=(
                "on" if r.get("enable") else "off", rule_when_text(r), rule_days_text(r), rule_state_text(r)))
        self.sched_master.set(state["enabled"])
        self.sched_info.config(text=f"{len(state['rules'])} of {state['max']} rules.  "
                                    f"{describe_next(state['next'], state['rules'])}")
        self.timer_lbl.config(text=describe_timer(state["timer"]))

    def sched_selected(self):
        sel = self.sched_tree.selection()
        if not self.sched_data or not sel:
            return None, None
        rule = next((r for r in self.sched_data["state"]["rules"] if str(r.get("id")) == sel[0]), None)
        return self.sched_data["root"], rule

    def sched_allowed(self, root, turns_off):
        """Same safety rules as the rest of the app, applied to rules that will fire by themselves."""
        key = self.device_key(root, root)
        if self.is_locked(key):
            messagebox.showinfo("Schedules", f"Toggling is disabled for {root.alias}, so rules that switch it "
                                             "on or off are blocked. Untick 'Disable toggling' on its card first.")
            return False
        if turns_off and key in self.priority:
            return messagebox.askyesno("Priority device", f"{root.alias} is a priority device, and this will "
                                                          "switch it OFF automatically.\n\nContinue?")
        return True

    def sched_add(self):
        root = self.sched_root()
        if root and self.sched_data:
            ScheduleDialog(self, root)
        else:
            messagebox.showinfo("Schedules", "Pick a device and let its rules load first.")

    def sched_edit(self):
        root, rule = self.sched_selected()
        if rule:
            ScheduleDialog(self, root, rule)

    def sched_save(self, root, rule, is_new):
        """Called by the editor. Returns True once the save has been started."""
        on = (rule.get("desired_states") or {}).get("on", True)
        if rule.get("enable", True) and not self.sched_allowed(root, not on):
            return False
        return self.sched_run(root, sched_save_job(root, rule, is_new, root.alias))

    def sched_toggle_rule(self):
        root, rule = self.sched_selected()
        if not rule:
            return
        new = dict(rule, enable=not rule.get("enable"))
        if new["enable"] and not self.sched_allowed(root, not (rule.get("desired_states") or {}).get("on", True)):
            return
        self.sched_run(root, sched_save_job(root, new, False, root.alias))

    def sched_delete(self):
        root, rule = self.sched_selected()
        if rule and messagebox.askyesno("Delete rule", f"Delete rule {rule.get('id')} "
                                                       f"({rule_when_text(rule)}) from {root.alias}?"):
            self.sched_run(root, sched_delete_job(root, rule["id"], root.alias))

    def sched_toggle_master(self):
        root, wanted = self.sched_root(), self.sched_master.get()
        if not (root and self.sched_data):
            self.sched_master.set(False)
            return
        rules = self.sched_data["state"]["rules"]
        if wanted:
            off_rules = any(r.get("enable") and not (r.get("desired_states") or {}).get("on", True) for r in rules)
            if not self.sched_allowed(root, off_rules):
                self.sched_master.set(False)
                return
        self.sched_run(root, sched_master_job(root, wanted, root.alias))

    def sched_backup(self):
        if self.sched_data:
            path = save_backup(self.sched_data["root"].alias, self.sched_data["state"])
            self.set_msg(f"Backup saved: {path}")

    def sched_restore(self):
        root = self.sched_root()
        if not root:
            return
        path = filedialog.askopenfilename(title="Restore rules from a backup", initialdir=backup_dir(),
                                          filetypes=[("Backup files", "*.json")])
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                backup = json.load(f)
            rules = backup["rules"]
        except (OSError, ValueError, KeyError):
            messagebox.showerror("Restore", "That doesn't look like a backup file made by this app.")
            return
        turns_off = any(r.get("enable") and not (r.get("desired_states") or {}).get("on", True) for r in rules)
        if not self.sched_allowed(root, turns_off):
            return
        if messagebox.askyesno("Restore", f"Replace ALL rules on {root.alias} with the {len(rules)} rule(s) in this "
                                          f"backup (taken from '{backup.get('device', '?')}')?\n\n"
                                          "The current rules are backed up first."):
            self.sched_run(root, sched_restore_job(root, backup, root.alias))

    def sched_timer_start(self):
        root = self.sched_root()
        if not root:
            return
        try:
            minutes = int(float(self.timer_min.get()))
            if not 1 <= minutes <= 1440:
                raise ValueError
        except ValueError:
            messagebox.showerror("Timer", "Enter a whole number of minutes from 1 to 1440.")
            return
        on = self.timer_action.get() == "Turn on"
        if self.sched_allowed(root, not on):
            self.sched_run(root, timer_job(root, minutes * 60, on, True))

    def sched_timer_cancel(self):
        root = self.sched_root()
        if root:
            self.sched_run(root, timer_job(root, None, None, False))

    # ---------------------------------------------------------------- profiles ----
    def refresh_profile_list(self):
        self.prof_list.delete(0, "end")
        for name, p in sorted(self.profiles.items()):
            bits = []
            if p.get("brightness") is not None:
                bits.append(f"{p['brightness']}%")
            if p.get("color_temp"):
                bits.append(f"{p['color_temp']} K")
            if p.get("hsv"):
                bits.append("color")
            self.prof_list.insert("end", f"{name}   —   {', '.join(bits) or 'no changes'}")

    def selected_profile(self):
        sel = self.prof_list.curselection()
        return sorted(self.profiles)[sel[0]] if sel else None

    def save_profile(self, old, new, prof):
        if old and old != new:
            self.profiles.pop(old, None)
            for sc in self.shortcuts:
                if sc.get("profile") == old:
                    sc["profile"] = new
        self.profiles[new] = prof
        self.save_state()
        self.refresh_profile_list()
        self.refresh_shortcut_list()

    def edit_profile(self):
        name = self.selected_profile()
        if name:
            ProfileDialog(self, name)

    def delete_profile(self):
        name = self.selected_profile()
        if not name:
            return
        used = [s for s in self.shortcuts if s.get("profile") == name]
        if used:
            messagebox.showerror("Profile", f"'{name}' is used by {len(used)} shortcut(s). "
                                            "Delete those first.")
            return
        del self.profiles[name]
        self.save_state()
        self.refresh_profile_list()

    # --------------------------------------------------------------- shortcuts ----
    def target_list(self):
        out = []
        for card in self.ordered_cards():
            root = card.root_dev
            child = card.dev.device_id if root.children else None
            dimmable = card.light is not None and card.light.has_feature("brightness")
            out.append([f"{card.dev.alias} ({card.dev.model})", root.host, child,
                        card.light is not None, dimmable, self.device_key(root, card.dev)])
        counts = {}
        for row in out:
            counts[row[0]] = counts.get(row[0], 0) + 1
        for row in out:
            if counts[row[0]] > 1:          # two identical names: tell them apart by address
                row[0] += f" - {row[1]}"
        return [tuple(row) for row in out]

    def next_shortcut_id(self):
        return max([s["id"] for s in self.shortcuts], default=0) + 1

    def find_target(self, sc):
        """(root, target) device a shortcut points at, found by permanent device id."""
        did = sc.get("device")
        if did:
            for root in self.roots.values():
                if root.device_id == did:
                    return root, root
                for c in root.children:
                    if c.device_id == did:
                        return root, c
            return None, None
        root = self.roots.get(sc.get("host"))       # made by an older version, not migrated yet
        if not root:
            return None, None
        child = sc.get("child")
        if child and root.children:
            return root, next((c for c in root.children if c.device_id == child), None)
        return root, root

    def _register_hotkey(self, sc):
        if not self.hk:
            return "needs Windows"
        hk = sc["hotkey"]
        return self.hk.register(sc["id"], hk["mods"], hk["vk"], repeat=sc["action"] in BRIGHTNESS_ACTIONS)

    def register_shortcuts(self):
        """(Re)register every shortcut, or release them all when disabled."""
        self.sc_status = {}
        if not self.hk:
            return
        for sc in self.shortcuts:
            self.hk.unregister(sc["id"])
            if not self.settings["shortcuts_enabled"]:
                self.sc_status[sc["id"]] = "paused"
                continue
            self.sc_status[sc["id"]] = self._register_hotkey(sc) or "active"

    def add_shortcut(self, sc):
        """Returns an error string, or None on success."""
        hk = sc["hotkey"]
        for other in self.shortcuts:
            if other["hotkey"]["mods"] == hk["mods"] and other["hotkey"]["vk"] == hk["vk"]:
                return "That key combination is already used by another shortcut."
        if not self.hk:
            return "Global shortcuts need Windows."
        if self.settings["shortcuts_enabled"]:
            err = self._register_hotkey(sc)
            if err:
                return (f"Couldn't register that key combination ({err}). Windows or another program "
                        "may already be using it - try a different one.")
        self.sc_status[sc["id"]] = "active" if self.settings["shortcuts_enabled"] else "paused"
        self.shortcuts.append(sc)
        self.save_state()
        self.refresh_shortcut_list()
        return None

    def edit_targets(self, sc, targets):
        """Device choices for editing sc -> (selected index, targets, index of the offline row or None)."""
        key = sc.get("device")
        if not key:                                   # made by an older version
            root, target = self.find_target(sc)
            key = self.device_key(root, target) if target else None
        if key:
            for i, row in enumerate(targets):
                if row[5] == key:
                    return i, targets, None
        # offline or forgotten: keep it selectable; guess what it can do from the shortcuts made for it
        mine = [s for s in self.shortcuts if s is sc or (key and s.get("device") == key)]
        light = any(s["action"] == "profile" or s["action"] in BRIGHTNESS_ACTIONS for s in mine)
        name = sc.get("device_name") or sc.get("host") or "Unknown device"
        row = (f"{name} (not connected)", sc.get("host"), sc.get("child"), light, light, key)
        return len(targets), [*targets, row], len(targets)

    def release_shortcut(self, sc):
        if self.hk:
            self.hk.unregister(sc["id"])

    def resume_shortcut(self, sc):
        if self.hk and self.settings["shortcuts_enabled"]:
            self.sc_status[sc["id"]] = self._register_hotkey(sc) or "active"

    def update_shortcut(self, old_sc, new_sc):
        """Replace old_sc with new_sc (same id). Returns an error string, or None on success."""
        if old_sc not in self.shortcuts:
            return "That shortcut no longer exists."
        hk = new_sc["hotkey"]
        for other in self.shortcuts:
            if (other["id"] != old_sc["id"] and other["hotkey"]["mods"] == hk["mods"]
                    and other["hotkey"]["vk"] == hk["vk"]):
                return "That key combination is already used by another shortcut."
        if not self.hk:
            return "Global shortcuts need Windows."
        new_sc["id"] = old_sc["id"]
        status = "paused"
        if self.settings["shortcuts_enabled"]:
            self.release_shortcut(old_sc)
            err = self._register_hotkey(new_sc)
            if err:
                self.resume_shortcut(old_sc)
                self.refresh_shortcut_list()
                return (f"Couldn't register that key combination ({err}). Windows or another program "
                        "may already be using it - try a different one.")
            status = "active"
        self.shortcuts[self.shortcuts.index(old_sc)] = new_sc
        self.sc_status[new_sc["id"]] = status
        self.save_state()
        self.refresh_shortcut_list()
        self.sc_tree.selection_set(str(new_sc["id"]))
        return None

    def edit_shortcut_dialog(self):
        sc = self.selected_shortcut()
        if sc:
            ShortcutDialog(self, sc)

    def on_shortcut_double(self, event):
        if self.sc_tree.identify_row(event.y):        # not on the headings or empty space
            self.edit_shortcut_dialog()

    def open_shortcut_dialog(self):
        if not self.cards:
            messagebox.showinfo("Shortcuts", "Connect at least one device first.")
            return
        ShortcutDialog(self)

    def refresh_shortcut_list(self):
        self.sc_tree.delete(*self.sc_tree.get_children())
        for sc in self.shortcuts:
            action = describe_action(sc)
            self.sc_tree.insert("", "end", iid=str(sc["id"]), values=(
                sc.get("device_name") or sc.get("host", ""), action, sc["hotkey"]["label"],
                self.sc_status.get(sc["id"], "")))

    def selected_shortcut(self):
        sel = self.sc_tree.selection()
        if not sel:
            return None
        return next((s for s in self.shortcuts if str(s["id"]) == sel[0]), None)

    def delete_shortcut(self):
        sc = self.selected_shortcut()
        if not sc:
            return
        if self.hk:
            self.hk.unregister(sc["id"])
        self.shortcuts.remove(sc)
        self.sc_status.pop(sc["id"], None)
        self.save_state()
        self.refresh_shortcut_list()

    def test_shortcut(self):
        sc = self.selected_shortcut()
        if sc:
            self.run_shortcut(sc["id"])


    def brightness_shortcut(self, sc, root, target, direction):
        """Up/down press: update the overlay instantly, send to the bulb in the background."""
        light = target.modules.get(Module.Light)
        if light is None or not light.has_feature("brightness"):
            self.notify("Tapo Desktop", f"{target.alias} can't be dimmed.")
            return
        key = target.device_id
        st = self.bri_state.setdefault(key, {"target": None, "sending": False, "stamp": 0.0, "last": 0.0})
        now = time.monotonic()
        if now - st["last"] < 0.05:        # auto-repeat faster than ~20/s adds nothing
            return
        st["last"] = now
        recent = st["target"] is not None and (st["sending"] or now - st["stamp"] < 2.0)
        if recent:
            base = st["target"]
        else:
            base = (light.brightness or 0) if target.is_on else 0
        new = next_brightness(base, direction, int(sc.get("step", 10)))
        if new == 0:                        # 'down' while the light is off: nothing to do
            self.osd.show(target.alias, 0, off=True)
            return
        st["target"], st["stamp"] = new, now
        self.osd.show(target.alias, new)
        if not st["sending"]:
            self.start_brightness_send(root, target, st)

    def start_brightness_send(self, root, target, st):
        st["sending"] = True

        def done(res, err):
            st["sending"] = False
            if err:
                st["target"] = None
                self.set_msg(f"{target.alias}: {err}")
                self.notify("Tapo Desktop", f"{target.alias}: {err}")
                return
            for card in self.cards.get(root.host, []):
                card.refresh()
            self.refresh_tray()
            if st["target"] is not None and st["target"] != res:   # pressed again while finishing
                self.start_brightness_send(root, target, st)

        self.runner.run(apply_brightness(root, target, st), done)

    def on_hotkey(self, hid):          # runs on the hotkey thread
        self.post(lambda: self.run_shortcut(hid))

    def run_shortcut(self, hid):
        sc = next((s for s in self.shortcuts if s["id"] == hid), None)
        if not sc:
            return
        root, target = self.find_target(sc)
        if not target:
            name = sc.get("device_name") or "That device"
            self.set_msg(f"{name} isn't connected.")
            self.notify("Tapo Desktop", f"{name} isn't connected.")
            return
        if self.is_locked(self.device_key(root, target)):
            # power can't change: block toggle/on/off outright, and don't let lighting actions switch it on
            if sc["action"] in ("toggle", "on", "off") or not target.is_on:
                text = f"Toggling is disabled for {target.alias}."
                self.set_msg(text)
                self.notify("Tapo Desktop", text)
                return
        if sc["action"] in BRIGHTNESS_ACTIONS:
            self.brightness_shortcut(sc, root, target, 1 if sc["action"] == "bri_up" else -1)
            return
        profile = self.profiles.get(sc.get("profile")) if sc["action"] == "profile" else None

        def done(res, err):
            for card in self.cards.get(root.host, []):
                card.refresh()
            self.refresh_tray()
            text = res if not err else f"{target.alias}: {err}"
            self.set_msg(text)
            self.notify("Tapo Desktop", text)

        def go():
            self.runner.run(run_action(root, target, sc, profile), done)

        verb = {"toggle": "toggle", "off": "turn off"}.get(sc["action"])
        if verb:
            self.confirm_risky(self.device_key(root, target), target.alias, verb, go)
        else:
            go()


if __name__ == "__main__":
    inst = SingleInstance()
    if inst.already:
        inst.notify_existing()   # ask the running copy to show its window
        sys.exit(0)
    App(inst, background="--background" in sys.argv).mainloop()
