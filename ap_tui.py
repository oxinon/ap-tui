#!/usr/bin/env python3
"""
ap-tui — Access Point Dashboard (Terminal)

Terminal replacement for the former Flask web dashboard. It still uses
the unchanged core logic from ap_manager.py (interface detection,
hostapd/dnsmasq control, NAT, autostart) — only the user interface is
now a curses TUI in the style of hmradio.py / dockerdash.py / news.py /
skript.py instead of a web server.

Contains ALL functions of the former web GUI:
    - detect Wi-Fi interfaces (incl. capabilities: AP mode, HT/VHT/HE,
      channels per band, DFS warning, driver, USB ID)
    - choose the uplink interface for internet forwarding
    - edit the complete configuration (SSID, password, band, channel,
      channel width, Wi-Fi standard, hidden SSID, AP IP, netmask,
      DHCP range, DNS, NAT/internet forwarding)
    - start/stop the access point, live status & connected devices
    - enable/disable autostart at system boot (systemd)
    - show the regulatory domain & missing programs (hostapd/dnsmasq/iw/...)

Keys (dashboard):
    c / e     edit configuration
    s         start / stop the access point
    a         enable / disable autostart at system boot
    r         refresh the view (interfaces, regdomain, binaries)
    q         quit

Must run as root (ip/iw/hostapd/dnsmasq/iptables need root privileges).
"""
import argparse
import curses
import ipaddress
import json
import os
import signal
import sys
import threading
import time

import ap_manager
from common import die

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

DEFAULT_CONFIG = {
    "iface": "",
    "ssid": "MyAccessPoint",
    "password": "",
    "band": "2.4",
    "channel": 6,
    "width": "20",
    "standard": "n",
    "hidden": False,
    "ap_ip": "192.168.50.1",
    "prefix": "24",
    "netmask": "255.255.255.0",
    "dhcp_start": "192.168.50.10",
    "dhcp_end": "192.168.50.100",
    "dns": "1.1.1.1",
    "share_internet": True,
    "uplink": "",
    "autostart_ap": False,
}


# ─────────────────────────────────────────────────────────
# Load / save / validate configuration
# ─────────────────────────────────────────────────────────

def load_config():
    if not os.path.exists(CONFIG_PATH):
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg)
        return merged
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULT_CONFIG)


def save_config(cfg):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def validate_ssid(v):
    if not v or len(v) > 32:
        return "SSID must be 1-32 characters long."
    return None


def validate_password(v):
    if v and len(v) < 8:
        return "At least 8 characters (or leave empty for an open network)."
    return None


def validate_ipv4(v):
    try:
        ipaddress.IPv4Address(v)
    except ValueError:
        return "Invalid IPv4 address."
    return None


def validate_prefix(v):
    try:
        n = int(v)
    except ValueError:
        return "Prefix must be a number (e.g. 24)."
    if not (0 <= n <= 32):
        return "Prefix must be between 0 and 32."
    return None


def validate_nonempty(v):
    if not v.strip():
        return "Must not be empty."
    return None


def validate_config_full(cfg):
    """Rough final check before saving (counterpart of validate_config() in the former app.py)."""
    errors = []
    e = validate_ssid(cfg.get("ssid", ""))
    if e:
        errors.append(e)
    e = validate_password(cfg.get("password", ""))
    if e:
        errors.append(e)
    for key, label in (("ap_ip", "AP-IP"), ("dhcp_start", "DHCP-Start"), ("dhcp_end", "DHCP-Ende")):
        e = validate_ipv4(str(cfg.get(key, "")))
        if e:
            errors.append(f"{label}: {e}")
    e = validate_prefix(str(cfg.get("prefix", "")))
    if e:
        errors.append(e)
    try:
        int(cfg.get("channel"))
    except (ValueError, TypeError):
        errors.append("Invalid channel.")
    return errors


# ─────────────────────────────────────────────────────────
# Format helpers
# ─────────────────────────────────────────────────────────

def format_duration(seconds):
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        return "–"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_bytes(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "–"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


# ─────────────────────────────────────────────────────────
# curses base widgets (in the style of the other oxpytools tools)
# ─────────────────────────────────────────────────────────

def safe_addstr(win, y, x, text, attr=0):
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


def draw_box(win, y, x, h, w, title=None, border_pair=3):
    try:
        win.addstr(y, x, "┌" + "─" * (w - 2) + "┐", curses.color_pair(border_pair))
        for i in range(1, h - 1):
            win.addstr(y + i, x, "│", curses.color_pair(border_pair))
            win.addstr(y + i, x + w - 1, "│", curses.color_pair(border_pair))
        win.addstr(y + h - 1, x, "└" + "─" * (w - 2) + "┘", curses.color_pair(border_pair))
        if title:
            win.addstr(y, x + 2, f" {title} ", curses.color_pair(border_pair) | curses.A_BOLD)
    except curses.error:
        pass


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def msg_box(stdscr, title, message, color=8):
    lines = []
    for raw in message.split("\n"):
        lines.append(raw)
    h, w = stdscr.getmaxyx()
    inner_w = min(max([len(l) for l in lines] + [len(title)]) + 4, w - 6)
    box_w = clamp(inner_w + 4, 30, w - 2)
    box_h = clamp(len(lines) + 4, 5, h - 2)
    y0, x0 = (h - box_h) // 2, (w - box_w) // 2
    win = curses.newwin(box_h, box_w, y0, x0)
    win.keypad(True)
    draw_box(win, 0, 0, box_h, box_w, title=title, border_pair=color)
    for i, l in enumerate(lines[:box_h - 3]):
        safe_addstr(win, 1 + i, 2, l[:box_w - 4], curses.color_pair(8))
    safe_addstr(win, box_h - 1, 2, "Press any key to close ...", curses.A_DIM)
    win.refresh()
    win.getch()


def confirm(stdscr, message, danger=False):
    h, w = stdscr.getmaxyx()
    box_w = clamp(len(message) + 6, 30, w - 2)
    box_h = 5
    y0, x0 = (h - box_h) // 2, (w - box_w) // 2
    win = curses.newwin(box_h, box_w, y0, x0)
    win.keypad(True)
    color = 7 if danger else 6
    draw_box(win, 0, 0, box_h, box_w, title="Confirm", border_pair=color)
    safe_addstr(win, 1, 2, message[:box_w - 4], curses.color_pair(color) | curses.A_BOLD)
    safe_addstr(win, 3, 2, "y / Enter = Yes      n / Esc = No", curses.A_DIM)
    win.refresh()
    while True:
        key = win.getch()
        if key in (ord('j'), ord('J'), ord('y'), ord('Y'), 10, 13, curses.KEY_ENTER):
            return True
        if key in (ord('n'), ord('N'), 27):
            return False


def prompt_text(stdscr, title, initial="", validator=None, hint=""):
    """Modal input field. Returns the string, or None on cancel (Esc)."""
    curses.curs_set(1)
    h, w = stdscr.getmaxyx()
    box_w = clamp(max(50, len(title) + 10, len(hint) + 6), 30, w - 4)
    box_h = 6
    y0, x0 = (h - box_h) // 2, (w - box_w) // 2
    buf = list(str(initial))
    pos = len(buf)
    err = ""
    try:
        while True:
            win = curses.newwin(box_h, box_w, y0, x0)
            win.keypad(True)
            draw_box(win, 0, 0, box_h, box_w, title=title, border_pair=3)
            text = "".join(buf)
            visible = text[-(box_w - 5):] if len(text) > box_w - 5 else text
            safe_addstr(win, 2, 2, " " * (box_w - 4))
            safe_addstr(win, 2, 2, visible, curses.color_pair(8))
            if hint:
                safe_addstr(win, 3, 2, hint[:box_w - 4], curses.A_DIM)
            if err:
                safe_addstr(win, 4, 2, err[:box_w - 4], curses.color_pair(7) | curses.A_BOLD)
            safe_addstr(win, box_h - 1, 2, "Enter: OK    Esc: cancel", curses.A_DIM)
            try:
                win.move(2, 2 + min(len(visible), box_w - 5))
            except curses.error:
                pass
            win.refresh()

            key = win.getch()
            if key in (10, 13, curses.KEY_ENTER):
                val = "".join(buf)
                if validator:
                    e = validator(val)
                    if e:
                        err = e
                        continue
                return val
            elif key == 27:
                return None
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                if pos > 0:
                    buf.pop(pos - 1)
                    pos -= 1
            elif key == curses.KEY_DC:
                if pos < len(buf):
                    buf.pop(pos)
            elif key == curses.KEY_LEFT:
                pos = max(0, pos - 1)
            elif key == curses.KEY_RIGHT:
                pos = min(len(buf), pos + 1)
            elif key in (curses.KEY_HOME,):
                pos = 0
            elif key in (curses.KEY_END,):
                pos = len(buf)
            elif 32 <= key <= 126:
                buf.insert(pos, chr(key))
                pos += 1
    finally:
        curses.curs_set(0)


def pick_from_list(stdscr, title, items, render_fn, initial=0):
    """Modal selection list. Returns the index, or None on cancel/empty."""
    if not items:
        msg_box(stdscr, title, "No entries found.", color=6)
        return None

    sel = clamp(initial, 0, len(items) - 1)
    scroll = 0
    h, w = stdscr.getmaxyx()
    box_h = clamp(len(items) + 4, 6, h - 4)
    box_w = clamp(w - 8, 40, w - 2)
    y0, x0 = (h - box_h) // 2, (w - box_w) // 2
    visible = box_h - 4

    while True:
        win = curses.newwin(box_h, box_w, y0, x0)
        win.keypad(True)
        draw_box(win, 0, 0, box_h, box_w, title=title, border_pair=3)

        if sel < scroll:
            scroll = sel
        elif sel >= scroll + visible:
            scroll = sel - visible + 1

        for i, item in enumerate(items[scroll:scroll + visible]):
            idx = scroll + i
            line = render_fn(item)[:box_w - 4].ljust(box_w - 4)
            attr = curses.color_pair(4) | curses.A_BOLD if idx == sel else curses.color_pair(8)
            safe_addstr(win, 1 + i, 2, line, attr)

        safe_addstr(win, box_h - 1, 2, "↑/↓ select   Enter confirm   Esc cancel"[:box_w - 4], curses.A_DIM)
        win.refresh()

        key = win.getch()
        if key in (curses.KEY_UP, ord('k')):
            sel = (sel - 1) % len(items)
        elif key in (curses.KEY_DOWN, ord('j')):
            sel = (sel + 1) % len(items)
        elif key in (curses.KEY_NPAGE,):
            sel = min(len(items) - 1, sel + visible)
        elif key in (curses.KEY_PPAGE,):
            sel = max(0, sel - visible)
        elif key in (10, 13, curses.KEY_ENTER):
            return sel
        elif key == 27:
            return None


# ─────────────────────────────────────────────────────────
# Background monitor (polls status + clients without blocking the UI)
# ─────────────────────────────────────────────────────────

class APMonitor:
    def __init__(self, ap, interval=2.0):
        self.ap = ap
        self.interval = interval
        self.lock = threading.Lock()
        self.status = {"running": False, "config": None, "uptime_seconds": None, "last_error": None}
        self.clients = []
        self.last_update = 0.0
        self._stop = threading.Event()
        self._force = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._force.set()

    def refresh_now(self):
        self._force.set()

    def _loop(self):
        while not self._stop.is_set():
            self._poll()
            self._force.wait(timeout=self.interval)
            self._force.clear()

    def _poll(self):
        status = self.ap.status()
        clients = self.ap.get_clients() if status.get("running") else []
        with self.lock:
            self.status = status
            self.clients = clients
            self.last_update = time.time()

    def snapshot(self):
        with self.lock:
            return dict(self.status), list(self.clients), self.last_update


# ─────────────────────────────────────────────────────────
# Selection dialogs: interface / uplink / channel
# ─────────────────────────────────────────────────────────

def render_iface(item):
    caps = item.get("capabilities") or {}
    ap_ok = "AP✓" if caps.get("ap_capable") else "AP✗"
    updown = "UP" if item.get("is_up") else "DOWN"
    usb = item.get("usb_id") or "–"
    driver = item.get("driver") or "–"
    return f"{item['ifname']:<10} {updown:<5} {ap_ok:<5} drv={driver:<14} usb={usb}"


def render_uplink(item):
    return f"{item['ifname']:<14} {'UP' if item.get('is_up') else 'DOWN'}"


def render_channel(item):
    dfs = "  ⚠ DFS" if item.get("dfs") else ""
    return f"Channel {item['channel']:<4} ({item['freq']:.0f} MHz){dfs}"


def get_interfaces_with_caps():
    interfaces = ap_manager.list_wireless_interfaces()
    for iface in interfaces:
        iface["capabilities"] = ap_manager.get_phy_capabilities(iface["phy"]) if iface["phy"] else None
    return interfaces


def iface_picker(stdscr, cfg):
    interfaces = get_interfaces_with_caps()
    if not interfaces:
        msg_box(stdscr, "Wi-Fi interfaces", "No Wi-Fi interfaces found (iw dev returns nothing).", color=7)
        return None
    initial = next((i for i, it in enumerate(interfaces) if it["ifname"] == cfg.get("iface")), 0)
    idx = pick_from_list(stdscr, "Choose Wi-Fi interface", interfaces, render_iface, initial)
    if idx is None:
        return None
    chosen = interfaces[idx]
    if chosen.get("capabilities") and not chosen["capabilities"].get("ap_capable"):
        if not confirm(stdscr, f"{chosen['ifname']} reports no AP mode. Choose it anyway?", danger=True):
            return None
    return chosen["ifname"]


def uplink_picker(stdscr, cfg):
    uplinks = ap_manager.list_candidate_uplinks(exclude_ifname=cfg.get("iface"))
    if not uplinks:
        msg_box(stdscr, "Uplink interface", "No other network interfaces found.", color=6)
        return None
    initial = next((i for i, it in enumerate(uplinks) if it["ifname"] == cfg.get("uplink")), 0)
    idx = pick_from_list(stdscr, "Choose uplink interface", uplinks, render_uplink, initial)
    if idx is None:
        return None
    return uplinks[idx]["ifname"]


def channel_picker(stdscr, cfg):
    iface = cfg.get("iface")
    band = cfg.get("band", "2.4")
    channels = None
    if iface:
        interfaces = get_interfaces_with_caps()
        entry = next((i for i in interfaces if i["ifname"] == iface), None)
        if entry and entry.get("capabilities"):
            channels = entry["capabilities"].get("bands", {}).get(band, [])

    if not channels:
        return prompt_text(
            stdscr, "Channel (manual)", str(cfg.get("channel", "")),
            validator=lambda v: None if v.strip().isdigit() else "Channel must be a number.",
            hint="No channel list detected (interface/iw missing) - enter the channel number manually.",
        )

    initial = next((i for i, c in enumerate(channels) if str(c["channel"]) == str(cfg.get("channel"))), 0)
    idx = pick_from_list(stdscr, f"Choose channel ({band} GHz)", channels, render_channel, initial)
    if idx is None:
        return None
    chosen = channels[idx]
    if chosen.get("dfs"):
        if not confirm(stdscr, f"Channel {chosen['channel']} uses DFS/radar detection. Choose it anyway?", danger=True):
            return None
    return str(chosen["channel"])


# ─────────────────────────────────────────────────────────
# Configuration editor
# ─────────────────────────────────────────────────────────

def band_choices(cfg):
    return ["2.4", "5"]


def standard_choices(cfg):
    return ["n", "ax"] if cfg.get("band") == "2.4" else ["n", "ac", "ax"]


def width_choices(cfg):
    return ["20", "40"] if cfg.get("standard") == "n" else ["20", "40", "80"]


def field_defs():
    return [
        {"key": "iface", "label": "Wi-Fi interface", "kind": "iface"},
        {"key": "ssid", "label": "SSID", "kind": "text", "validator": validate_ssid},
        {"key": "password", "label": "Password (empty = open network)", "kind": "text", "validator": validate_password},
        {"key": "band", "label": "Band (GHz)", "kind": "choice", "choices_fn": band_choices},
        {"key": "channel", "label": "Channel", "kind": "channel"},
        {"key": "width", "label": "Channel width (MHz)", "kind": "choice", "choices_fn": width_choices},
        {"key": "standard", "label": "Wi-Fi standard", "kind": "choice", "choices_fn": standard_choices},
        {"key": "hidden", "label": "Hidden SSID", "kind": "bool"},
        {"key": "ap_ip", "label": "AP IP address", "kind": "text", "validator": validate_ipv4},
        {"key": "prefix", "label": "Prefix (CIDR)", "kind": "text", "validator": validate_prefix},
        {"key": "netmask", "label": "Netmask", "kind": "text", "validator": validate_nonempty},
        {"key": "dhcp_start", "label": "DHCP start", "kind": "text", "validator": validate_ipv4},
        {"key": "dhcp_end", "label": "DHCP end", "kind": "text", "validator": validate_ipv4},
        {"key": "dns", "label": "DNS server", "kind": "text", "validator": validate_nonempty},
        {"key": "share_internet", "label": "Internet forwarding (NAT)", "kind": "bool"},
        {"key": "uplink", "label": "Uplink interface", "kind": "uplink"},
    ]


def field_value_str(cfg, f):
    v = cfg.get(f["key"])
    if f["kind"] == "bool":
        return "Yes" if v else "No"
    if f["key"] == "password":
        return ("•" * min(len(v), 16)) if v else "(open, no password)"
    if f["key"] == "uplink" and not cfg.get("share_internet"):
        return f"{v or '–'}  (forwarding off)"
    if v in (None, ""):
        return "–"
    return str(v)


def run_config_editor(stdscr, cfg):
    """Edits a working copy of cfg. Saves only on 's', discards on Esc."""
    wcfg = dict(cfg)
    fields = field_defs()
    sel = 0
    changed = False
    status_msg = ""

    curses.curs_set(0)
    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < MIN_H or w < MIN_W:
            draw_too_small(stdscr, h, w)
            key = stdscr.getch()
            if key == 27:
                return cfg, False
            continue
        header = " KONFIGURATION".ljust(w - 12) + "BEARBEITEN "
        safe_addstr(stdscr, 0, 0, header[:w], curses.color_pair(1) | curses.A_BOLD)

        y = 2
        box_w = clamp(w - 4, 40, w - 2)
        # Reserve space for the status line, the key hints and one free line
        # at the very bottom (see the comment in draw_dashboard), so the
        # footer never ends up on the very last terminal line.
        max_box_h = max(h - 8, 6)
        box_h = clamp(len(fields) + 3, 8, max_box_h)
        draw_box(stdscr, y, 2, box_h, box_w, title="Fields")

        visible = box_h - 2
        scroll = 0 if sel < visible else sel - visible + 1
        label_w = max(len(f["label"]) for f in fields) + 2

        for i, f in enumerate(fields[scroll:scroll + visible]):
            idx = scroll + i
            row = y + 1 + i
            label = f["label"].ljust(label_w)
            val = field_value_str(wcfg, f)
            line = f" {label}{val}"
            line = line[:box_w - 2].ljust(box_w - 2)
            attr = curses.color_pair(4) | curses.A_BOLD if idx == sel else curses.color_pair(8)
            safe_addstr(stdscr, row, 3, line, attr)

        footer_y = min(y + box_h + 1, h - 3)
        if status_msg:
            safe_addstr(stdscr, footer_y, 2, status_msg[:w - 4], curses.color_pair(6))
            footer_y += 1
        safe_addstr(stdscr, min(footer_y, h - 2), 2,
                    "↑/↓ select   Enter edit/choose   s save & back   Esc discard",
                    curses.color_pair(3))

        stdscr.refresh()
        key = stdscr.getch()

        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        elif key in (curses.KEY_UP, ord('k')):
            sel = (sel - 1) % len(fields)
        elif key in (curses.KEY_DOWN, ord('j')):
            sel = (sel + 1) % len(fields)
        elif key == 27:  # Esc
            if changed and not confirm(stdscr, "Discard changes?", danger=True):
                continue
            return cfg, False
        elif key == ord('s'):
            errors = validate_config_full(wcfg)
            if errors:
                msg_box(stdscr, "Invalid configuration", "\n".join(errors), color=7)
                continue
            save_config(wcfg)
            return wcfg, changed
        elif key in (10, 13, curses.KEY_ENTER, ord(' ')):
            f = fields[sel]
            kind = f["kind"]
            if kind == "bool":
                wcfg[f["key"]] = not wcfg.get(f["key"])
                changed = True
            elif kind == "choice":
                choices = f["choices_fn"](wcfg)
                cur = wcfg.get(f["key"])
                initial = choices.index(cur) if cur in choices else 0
                idx = pick_from_list(stdscr, f["label"], choices, lambda c: str(c), initial)
                if idx is not None:
                    wcfg[f["key"]] = choices[idx]
                    if f["key"] == "band" and wcfg.get("standard") not in standard_choices(wcfg):
                        wcfg["standard"] = "n"
                    if f["key"] in ("band", "standard") and wcfg.get("width") not in width_choices(wcfg):
                        wcfg["width"] = "20"
                    changed = True
            elif kind == "iface":
                val = iface_picker(stdscr, wcfg)
                if val is not None:
                    wcfg["iface"] = val
                    changed = True
            elif kind == "uplink":
                val = uplink_picker(stdscr, wcfg)
                if val is not None:
                    wcfg["uplink"] = val
                    changed = True
            elif kind == "channel":
                val = channel_picker(stdscr, wcfg)
                if val is not None:
                    wcfg["channel"] = val
                    changed = True
            elif kind == "text":
                val = prompt_text(stdscr, f["label"], wcfg.get(f["key"], ""), validator=f.get("validator"))
                if val is not None:
                    wcfg[f["key"]] = val
                    changed = True
            curses.curs_set(0)


# ─────────────────────────────────────────────────────────
# Dashboard
# ─────────────────────────────────────────────────────────

# Minimum size at which the dashboard layout still fits cleanly (two
# side-by-side boxes + device list + footer). Below that we show a clear
# hint instead of a broken, wrapped layout.
MIN_H, MIN_W = 22, 78


def draw_too_small(stdscr, h, w):
    stdscr.erase()
    msg = f"Terminal too small ({w}x{h}). Please enlarge to at least {MIN_W}x{MIN_H} …"
    row = max(h // 2, 0)
    col = max((w - len(msg)) // 2, 0)
    safe_addstr(stdscr, row, col, msg[:max(w - 1, 0)], curses.color_pair(7) | curses.A_BOLD)
    stdscr.refresh()


def draw_dashboard(stdscr, cfg, monitor, binaries_missing, regdomain, autostart, status_msg):
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < MIN_H or w < MIN_W:
        draw_too_small(stdscr, h, w)
        return
    status, clients, last_update = monitor.snapshot()
    running = status.get("running", False)

    state_txt = "RUNNING" if running else "STOPPED"
    header = " OX-AP-DASHBOARD".ljust(w - len(state_txt) - 2) + state_txt + " "
    attr = curses.color_pair(1) | curses.A_BOLD
    safe_addstr(stdscr, 0, 0, header[:w], attr)

    y = 1
    if binaries_missing:
        warn = f"⚠ Missing programs: {', '.join(binaries_missing)} — please install them."
        safe_addstr(stdscr, y, 1, warn[:w - 2], curses.color_pair(7) | curses.A_BOLD)
        y += 1

    y += 1
    margin = 1
    gap = 2
    avail_w = max(w - 3, 20)
    left_w = max(avail_w // 2, 30)
    right_x = margin + left_w + gap
    right_w = max(avail_w - left_w - gap, 26)
    box_h = 11

    # ── Box: configuration ──
    draw_box(stdscr, y, margin, box_h, left_w, title="Configuration")
    lines = [
        f"Interface     {cfg.get('iface') or '– (not chosen)'}",
        f"SSID          {cfg.get('ssid')}",
        f"Security      {'WPA2-PSK' if cfg.get('password') else 'Open (no password)'}",
        f"Band/channel  {cfg.get('band')} GHz, channel {cfg.get('channel')}, {cfg.get('width')} MHz",
        f"Standard      802.11{cfg.get('standard')}   {'(hidden)' if cfg.get('hidden') else ''}",
        f"AP-IP         {cfg.get('ap_ip')}/{cfg.get('prefix')}",
        f"DHCP range    {cfg.get('dhcp_start')} – {cfg.get('dhcp_end')}",
        f"DNS           {cfg.get('dns')}",
        f"Forwarding    {'ON → ' + cfg.get('uplink') if cfg.get('share_internet') and cfg.get('uplink') else 'OFF'}",
    ]
    for i, l in enumerate(lines):
        safe_addstr(stdscr, y + 1 + i, margin + 2, l[:left_w - 4], curses.color_pair(8))

    # ── Box: Status ──
    draw_box(stdscr, y, right_x, box_h, right_w, title="Status")
    state_pair = curses.color_pair(2) if running else curses.color_pair(7)
    safe_addstr(stdscr, y + 1, right_x + 2, f"[{state_txt}]", state_pair | curses.A_BOLD)
    uptime_txt = format_duration(status.get("uptime_seconds")) if running else "–"
    safe_addstr(stdscr, y + 2, right_x + 2, f"Uptime        {uptime_txt}", curses.color_pair(8))
    safe_addstr(stdscr, y + 3, right_x + 2, f"Regdomain     {regdomain or '–'}", curses.color_pair(8))
    auto_txt = "active" if autostart.get("enabled") else "inactive"
    auto_pair = curses.color_pair(2) if autostart.get("enabled") else curses.color_pair(8)
    safe_addstr(stdscr, y + 4, right_x + 2, "Autostart     ", curses.color_pair(8))
    safe_addstr(stdscr, y + 4, right_x + 16, auto_txt, auto_pair)
    safe_addstr(stdscr, y + 5, right_x + 2, f"Devices       {len(clients)}", curses.color_pair(8))
    age = time.time() - last_update if last_update else 0
    safe_addstr(stdscr, y + 6, right_x + 2, f"Updated       {age:.0f}s ago", curses.color_pair(8) | curses.A_DIM)

    err = status.get("last_error")
    if err:
        err_line = err.splitlines()[0] if err else ""
        safe_addstr(stdscr, y + 8, right_x + 2, "Last error:", curses.color_pair(7) | curses.A_BOLD)
        safe_addstr(stdscr, y + 9, right_x + 2, err_line[:right_w - 4], curses.color_pair(7))

    # ── Box: connected devices ──
    y += box_h + 1
    box_w = left_w + gap + right_w
    # Compute the footer (status message + key hints) from the bottom edge
    # and always keep the VERY LAST terminal line free: ncurses cannot write
    # the bottom-right cell of a window without addstr() raising a
    # curses.error (cursor overflow) - safe_addstr() swallows it, so the
    # line would simply stay invisible. Hence the deliberate 1-line buffer.
    footer_h = 2
    bottom_margin = 1
    list_bottom = max(h - footer_h - bottom_margin, y + 6)
    list_h = max(list_bottom - y, 6)
    draw_box(stdscr, y, margin, list_h, box_w, title="Connected devices")
    header_row = f"   {'MAC':<18}{'IP':<16}{'Hostname':<18}{'Signal':>7}  {'Time':<10}{'RX':>9}  {'TX':>9}"
    safe_addstr(stdscr, y + 1, margin + 1, header_row[:box_w - 2], curses.color_pair(8) | curses.A_UNDERLINE)

    visible_rows = list_h - 3
    if not running:
        safe_addstr(stdscr, y + 3, margin + 3, "Access point is stopped.", curses.color_pair(8) | curses.A_DIM)
    elif not clients:
        safe_addstr(stdscr, y + 3, margin + 3, "No devices connected.", curses.color_pair(8) | curses.A_DIM)
    else:
        for i, c in enumerate(clients[:visible_rows]):
            row = y + 2 + i
            signal = c.get("signal")
            sig_txt = f"{signal} dBm" if signal is not None else "–"
            sig_pair = curses.color_pair(8)
            if signal is not None:
                sig_pair = curses.color_pair(5) if signal > -60 else (curses.color_pair(6) if signal > -75 else curses.color_pair(7))
            line = (f" {c.get('mac', ''):<18}{(c.get('ip') or '–'):<16}{(c.get('hostname') or '–'):<18}"
                    f"{sig_txt:>7}  {format_duration(c.get('connected_time')):<10}"
                    f"{format_bytes(c.get('rx_bytes')):>9}  {format_bytes(c.get('tx_bytes')):>9}")
            safe_addstr(stdscr, row, margin + 1, line[:box_w - 2].ljust(box_w - 2), sig_pair)

    footer_y = y + list_h
    safe_addstr(stdscr, footer_y, 2, status_msg[:w - 4], curses.color_pair(6))
    safe_addstr(stdscr, footer_y + 1, 2,
                "c configuration   s start/stop   a autostart   r refresh   q quit",
                curses.color_pair(3))

    stdscr.refresh()


def do_start(stdscr, ap, cfg, monitor):
    if not cfg.get("iface"):
        msg_box(stdscr, "Error", "Please choose a Wi-Fi interface in the configuration first.", color=7)
        return "Start failed: no interface chosen."
    try:
        ap.start(cfg)
        monitor.refresh_now()
        return f"Access point started (SSID: {cfg.get('ssid')})."
    except Exception as e:
        msg_box(stdscr, "Error while starting", str(e), color=7)
        return "Start failed."


def do_stop(stdscr, ap, monitor):
    try:
        ap.stop()
        monitor.refresh_now()
        return "Access point stopped."
    except Exception as e:
        msg_box(stdscr, "Error while stopping", str(e), color=7)
        return "Stop failed."


def do_toggle_autostart(stdscr, cfg):
    cur = ap_manager.autostart_status()
    enable = not cur.get("enabled")
    try:
        if enable:
            ap_manager.autostart_enable()
        else:
            ap_manager.autostart_disable()
        cfg["autostart_ap"] = enable
        save_config(cfg)
        return f"Autostart at system boot {'enabled' if enable else 'disabled'}.", ap_manager.autostart_status()
    except Exception as e:
        msg_box(stdscr, "Error", str(e), color=7)
        return "Changing autostart failed.", cur


def run_tui(stdscr):
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.timeout(300)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_GREEN)   # Header-Bar
    curses.init_pair(2, curses.COLOR_GREEN, -1)                   # OK / running
    curses.init_pair(3, curses.COLOR_CYAN, -1)                    # box frame
    curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_CYAN)    # selected row
    curses.init_pair(5, curses.COLOR_GREEN, -1)                   # good signal
    curses.init_pair(6, curses.COLOR_YELLOW, -1)                  # medium / warning
    curses.init_pair(7, curses.COLOR_RED, -1)                     # bad / error / stopped
    curses.init_pair(8, curses.COLOR_WHITE, -1)                   # normal text

    cfg = load_config()
    ap = ap_manager.AccessPoint()
    monitor = APMonitor(ap, interval=2.0)
    monitor.start()

    binaries_missing = ap_manager.check_binaries()
    regdomain = ap_manager.get_regulatory_domain()
    autostart = ap_manager.autostart_status()
    status_msg = "Ready."
    if binaries_missing:
        status_msg = "Warning: required programs are missing (see above)."

    try:
        while True:
            draw_dashboard(stdscr, cfg, monitor, binaries_missing, regdomain, autostart, status_msg)

            try:
                key = stdscr.getch()
            except curses.error:
                key = -1

            if key == curses.KEY_RESIZE:
                # ncurses does not always update LINES/COLS reliably before
                # getmaxyx() is read in the next draw_dashboard() call -
                # trigger it explicitly here and redraw completely instead
                # of building on remnants of the old layout.
                curses.update_lines_cols()
                stdscr.erase()
                stdscr.refresh()
            elif key in (ord('c'), ord('e')):
                cfg, changed = run_config_editor(stdscr, cfg)
                if changed:
                    status_msg = "Configuration saved."
                curses.curs_set(0)
                stdscr.nodelay(True)
                stdscr.timeout(300)
            elif key == ord('s'):
                status, _, _ = monitor.snapshot()
                if status.get("running"):
                    if confirm(stdscr, "Really stop the access point?"):
                        status_msg = "Stopping access point ..."
                        draw_dashboard(stdscr, cfg, monitor, binaries_missing, regdomain, autostart, status_msg)
                        status_msg = do_stop(stdscr, ap, monitor)
                else:
                    status_msg = "Starting access point ... (may take a few seconds)"
                    draw_dashboard(stdscr, cfg, monitor, binaries_missing, regdomain, autostart, status_msg)
                    status_msg = do_start(stdscr, ap, cfg, monitor)
            elif key == ord('a'):
                status_msg, autostart = do_toggle_autostart(stdscr, cfg)
            elif key == ord('r'):
                binaries_missing = ap_manager.check_binaries()
                regdomain = ap_manager.get_regulatory_domain()
                autostart = ap_manager.autostart_status()
                monitor.refresh_now()
                status_msg = "Refreshed."
            elif key == ord('q'):
                status, _, _ = monitor.snapshot()
                if status.get("running"):
                    warn = ("The access point keeps running in the background, even after "
                            "this dashboard is closed. Really quit?")
                    if not confirm(stdscr, warn, danger=True):
                        continue
                break
    finally:
        monitor.stop()


# ─────────────────────────────────────────────────────────
# Non-interactive autostart service (systemd)
# ─────────────────────────────────────────────────────────

def run_daemon():
    """Called at system boot by the systemd service (ap_tui.py --daemon).
    Starts the access point with the saved configuration (if autostart
    is enabled) and then keeps the process alive, so systemd can manage
    the service and cleanly tear the access point down when stopping."""
    cfg = load_config()
    ap = ap_manager.AccessPoint()
    stop_event = threading.Event()

    def handle_signal(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    if cfg.get("autostart_ap") and cfg.get("iface"):
        started = False
        for attempt in range(6):
            try:
                ap.start(cfg)
                print(f"Access point started automatically (SSID: {cfg.get('ssid')}).")
                started = True
                break
            except Exception as e:
                print(f"Autostart attempt {attempt + 1}/6 failed: {e}")
                if stop_event.wait(timeout=5):
                    break
        if not started and not stop_event.is_set():
            print("Automatic start of the access point failed after several attempts.")
    else:
        print("Autostart disabled or no interface configured - service stays inactive.")

    while not stop_event.is_set():
        stop_event.wait(timeout=2)

    if ap.is_running:
        print("Stopping access point ...")
        ap.stop()


def main():
    parser = argparse.ArgumentParser(
        prog="ap-tui",
        description="Access point terminal dashboard",
    )
    parser.add_argument("--daemon", action="store_true",
                         help="Non-interactive mode for the systemd autostart service")
    args = parser.parse_args()

    if os.geteuid() != 0:
        die("This program must run as root (sudo), because ip/iw/hostapd/dnsmasq/iptables "
            "need root privileges.")

    if args.daemon:
        run_daemon()
        return

    try:
        curses.wrapper(run_tui)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
