#!/usr/bin/env python3
"""
pocketcli - Terminal client for Pocket Casts
Browse podcasts, play episodes, sync progress bidirectionally.
"""

VERSION = "1.13.3"
BUILD   = "2026-12-28"

import os
import re
import sys
import json
import time
import socket
import curses
import tempfile
import subprocess
import configparser
import threading
import random
import uuid as uuidlib
import html
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

# ─────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────

CONFIG_DIR  = Path.home() / ".config" / "pocketcli"
CONFIG_FILE = CONFIG_DIR / "config.ini"
THEMES_DIR  = CONFIG_DIR / "themes"
BASE_URL    = "https://api.pocketcasts.com"
CACHE_URL   = "https://podcast-api.pocketcasts.com"
ITUNES_URL  = "https://itunes.apple.com/search"
LISTS_URL   = "https://lists.pocketcasts.com"
USER_AGENT  = f"pocketcli/{VERSION}"

# Pocket Casts files things under this fixed "podcast" id when an uploaded
# file (audiobook) sits in Up Next
FILE_PODCAST_UUID = "da7aba5e-f11e-f11e-f11e-da7aba5ef11e"

# Resume rules. A position inside the first RESUME_MIN seconds is not worth
# resuming, a resumed episode backs up RESUME_REWIND seconds for context, and
# an episode stopped inside its last PLAYED_TAIL seconds counts as played.
SEEK_BACK     = 15     # the same jumps as the web player
SEEK_FORWARD  = 30

RESUME_MIN    = 15
RESUME_REWIND = 5
PLAYED_TAIL   = 60


def _runtime_dir():
    """Directory for the mpv IPC socket: private to the user when possible."""
    d = os.environ.get("XDG_RUNTIME_DIR")
    if d and os.path.isdir(d) and os.access(d, os.W_OK):
        return d
    return tempfile.gettempdir()

def status_path():
    """Where the running player writes its state for `pocketcli status`."""
    return Path(_runtime_dir()) / "pocketcli-status.json"


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def read_status():
    """State of the running player, or {"state": "off"} when none runs."""
    try:
        data = json.loads(status_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "off"}
    if not isinstance(data, dict) or not _pid_alive(data.get("pid")):
        return {"state": "off"}
    return data


def status_line(st):
    """One line for status bars: ▶ Title - Podcast 12:34 / 56:00."""
    if st.get("state") in (None, "off"):
        return "pocketcli is not running"
    if not st.get("title"):
        return "pocketcli: nothing playing"
    icon  = {"playing": "▶", "paused": "⏸"}.get(st.get("state"), "■")
    pod   = f" - {st['podcast']}" if st.get("podcast") else ""
    times = ""
    if st.get("position") or st.get("duration"):
        times = f"  {fmt_dur(st.get('position'))} / {fmt_dur(st.get('duration'))}"
    return f"{icon} {st['title']}{pod}{times}"


def control_path(pid):
    """Socket a running player takes `pocketcli pause` and friends on."""
    return Path(_runtime_dir()) / f"pocketcli-ctl-{int(pid)}.sock"


def speed_index(speed):
    """Index in SPEEDS closest to a speed."""
    return min(range(len(SPEEDS)), key=lambda i: (abs(SPEEDS[i] - speed), -i))


CONTROL_COMMANDS = ("play", "pause", "toggle", "next", "seek")


def send_command(command):
    """Hand a command to the running player. Returns None or an error."""
    st = read_status()
    if st.get("state") == "off":
        return "pocketcli is not running"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.settimeout(1)
        sock.sendto(command.encode(), str(control_path(st["pid"])))
    except OSError:
        return "the running pocketcli does not take commands (restart it)"
    finally:
        sock.close()
    return None


def watch_status(as_json=False, interval=1.0):
    """Print the player state each time it changes, until Ctrl-C."""
    last = None
    try:
        while True:
            st   = read_status()
            line = json.dumps(st, ensure_ascii=False) if as_json else status_line(st)
            if line != last:
                print(line, flush=True)
                last = line
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:
        # The reader went away; keep Python from complaining on exit
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


# Tab definitions: (key, label, view, queue_mode)
TABS = [
    ("1", "Podcasts",    "podcasts",  None),
    ("2", "In Progress", "queue",     "in_progress"),
    ("3", "New",         "queue",     "new"),
    ("4", "Starred",     "queue",     "starred"),
    ("5", "Files",       "files",     None),
    ("6", "Discover",    "discover",  None),
    ("7", "Up Next",     "queue",     "up_next"),
    ("8", "History",     "queue",     "history"),
]

# Discover sub-modes
DISCOVER_MODES = [
    ("trending", "Trending"),
    ("popular",  "Popular"),
    ("featured", "Featured"),
]

SPEEDS      = [n / 10 for n in range(5, 31)]     # 0.5x to 3.0x
# Versions up to 1.12.2 saved a position in this list instead of the speed
_OLD_SPEEDS = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0]

VOLUME_STEP = 5
VOLUME_MAX  = 150

# Voice boost: evens out loudness so quiet voices come up
BOOST_FILTER = "lavfi=[dynaudnorm=f=250:g=15:p=0.9]"

SILENCE_FILTERS = {
    0: None,
    # lavfi wrapper required for ffmpeg filters in mpv
    # stop_periods=-1 prevents mpv from stopping at detected silence at end of file
    1: "lavfi=[silenceremove=start_periods=1:start_silence=0.5:start_threshold=-40dB:stop_periods=-1:stop_silence=0.5:stop_threshold=-40dB]",
    2: "lavfi=[silenceremove=start_periods=1:start_silence=0.3:start_threshold=-35dB:stop_periods=-1:stop_silence=0.3:stop_threshold=-35dB]",
    3: "lavfi=[silenceremove=start_periods=1:start_silence=0.15:start_threshold=-30dB:stop_periods=-1:stop_silence=0.15:stop_threshold=-30dB]",
}

def audio_filters(skip_silence, boost):
    """The mpv --af value for the current settings, "" for none."""
    chain = [SILENCE_FILTERS.get(skip_silence), BOOST_FILTER if boost else None]
    return ",".join(f for f in chain if f)


# ─────────────────────────────────────────────
# Key registry
# ─────────────────────────────────────────────
#
# One table describes every key: what it does, where it applies and how it is
# shown. The dispatcher, the keymap overlay (?), the footer and player badges
# and `pocketcli --keys` (the README tables) all read it, so they cannot drift
# apart. To add a key: add a row here and an _act_<name> method on PocketTUI.

# Keys are grouped by what you want to do
SEC_PLAY  = "Playback"
SEC_SOUND = "Sound"
SEC_LIB   = "Episodes and files"
SEC_QUEUE = "Up Next"
SEC_NAV   = "Getting around"
SECTIONS  = (SEC_PLAY, SEC_SOUND, SEC_LIB, SEC_QUEUE, SEC_NAV)
# The ? overlay on a wide terminal: these groups side by side
HELP_COLUMNS = ((SEC_PLAY, SEC_LIB), (SEC_SOUND, SEC_QUEUE, SEC_NAV))


def _bind(keys, action, arg=None):
    """keys: characters or curses key codes that trigger PocketTUI._act_<action>(arg)."""
    return (tuple(ord(k) if isinstance(k, str) else k for k in keys), action, arg)


class KeyRow:
    """One line of the keymap.

    section      heading it is listed under
    label, desc  how the key and its action read in the README tables
    short        fewer words for the ? overlay, "" to leave the row out of it
    key          the key as the overlay shows it (default: label)
    binds        list of _bind(); empty for keys handled by the input loop itself
    views        views where the key is active (None = everywhere); the Up Next
                 tab counts as its own view, "upnext" (see PocketTUI._ctx)
    needs        "mpv" when the key only works while something is playing
    pbadge       short text for the player hint row (None = not shown there)
    blabel       short key label for that row (default: label)
    """
    __slots__ = ("section", "label", "desc", "short", "key", "binds", "views",
                 "needs", "pbadge", "blabel")

    def __init__(self, section, label, desc, short="", key="", binds=(), views=None,
                 needs=None, pbadge=None, blabel=None):
        self.section     = section
        self.label       = label
        self.desc        = desc
        self.binds       = list(binds)
        self.views       = views
        self.needs       = needs
        self.short       = short              # text in the ? overlay, "" to omit
        self.key         = key or label.replace(" / ", " ")   # key shown there
        self.pbadge      = pbadge
        self.blabel      = blabel or label


_ENTER = (curses.KEY_ENTER, 10, 13)

KEYMAP = [
    # ── Playback ──
    KeyRow(SEC_PLAY, "Space / p", "Play / Pause", "Play / pause", key="Space",
           binds=[_bind([" ", "p"], "toggle_play")], pbadge="pause", blabel="Spc"),
    KeyRow(SEC_PLAY, "← →",    f"Seek -{SEEK_BACK} / +{SEEK_FORWARD} seconds",
           f"Back {SEEK_BACK}s / forward {SEEK_FORWARD}s",
           binds=[_bind([curses.KEY_RIGHT], "seek", SEEK_FORWARD),
                  _bind([curses.KEY_LEFT], "seek", -SEEK_BACK)],
           needs="mpv", pbadge=f"-{SEEK_BACK}/+{SEEK_FORWARD}s", blabel="←→"),
    KeyRow(SEC_PLAY, "] / [",  "Speed up / down", "Speed", key="[ ]",
           binds=[_bind(["]"], "speed", 1), _bind(["["], "speed", -1)], pbadge="speed", blabel="[ ]"),
    KeyRow(SEC_PLAY, "n / N",  "Next / previous chapter", "Next / prev chapter",
           binds=[_bind(["n"], "chapter", 1), _bind(["N"], "chapter", -1)],
           needs="mpv", pbadge="chapter", blabel="n/N"),
    KeyRow(SEC_PLAY, "C",      "Chapter list: jump to any chapter", "Chapter list",
           binds=[_bind(["C"], "chapter_list")], needs="mpv", pbadge="list"),
    KeyRow(SEC_PLAY, "z",      "Sleep timer (5 / 15 / 30 / 60 min, or end of chapter)",
           "Sleep timer", binds=[_bind(["z"], "sleep_menu")], pbadge="sleep"),
    KeyRow(SEC_PLAY, "c",      "Continue with Up Next when an episode ends: on / off",
           "Autoplay on/off", binds=[_bind(["c"], "autoplay")]),

    # ── Sound ──
    KeyRow(SEC_SOUND, "+ / -", "Volume up / down (up to 150%)", "Volume", key="+ -",
           binds=[_bind(["+", "="], "volume", 1), _bind(["-"], "volume", -1)]),
    KeyRow(SEC_SOUND, "M",     "Mute / unmute", "Mute", binds=[_bind(["M"], "mute")]),
    KeyRow(SEC_SOUND, "v",     "Voice boost: even out quiet voices", "Voice boost",
           binds=[_bind(["v"], "boost")]),
    KeyRow(SEC_SOUND, "S",     "Skip silence: off / normal / medium / aggressive",
           "Skip silence", binds=[_bind(["S"], "cycle_silence")]),

    # ── Episodes and files ──
    KeyRow(SEC_LIB, "Enter",   "Open, play or subscribe to the selected item", "Open / play",
           binds=[_bind(_ENTER, "select")]),
    KeyRow(SEC_LIB, "d",       "Show episode description and chapters", "Description",
           binds=[_bind(["d"], "describe")], views=("episodes", "queue")),
    KeyRow(SEC_LIB, "m",       "Mark the selected episode as played / not played",
           "Played / not played",
           binds=[_bind(["m"], "mark_played")], views=("episodes", "queue", "upnext", "files")),
    KeyRow(SEC_LIB, "s",       "Star / unstar the selected episode", "Star",
           binds=[_bind(["s"], "star")], views=("episodes", "queue")),
    KeyRow(SEC_LIB, "/",       "Search episodes or discover podcasts", "Search",
           binds=[_bind(["/"], "search")], views=("podcasts", "episodes", "discover")),
    KeyRow(SEC_LIB, "r",       "Reload the current list", "Reload",
           binds=[_bind(["r"], "reload")], views=("podcasts", "queue", "upnext", "files")),
    KeyRow(SEC_LIB, "u",       "Unsubscribe from selected podcast (Podcasts tab)", "Unsubscribe",
           binds=[_bind(["u"], "unsubscribe")], views=("podcasts",)),
    KeyRow(SEC_LIB, "x",       "Delete selected file from cloud (Files tab)", "Delete file",
           binds=[_bind(["x"], "delete_file")], views=("files",)),

    # ── Up Next ──
    KeyRow(SEC_QUEUE, "a / A", "Add to Up Next: at the end / right after the current one",
           "Add: last / next",
           binds=[_bind(["a"], "queue_add", "last"), _bind(["A"], "queue_add", "next")],
           views=("episodes", "queue", "files")),
    KeyRow(SEC_QUEUE, "K / J", "Move the selected item up / down (Up Next tab)", "Move up / down",
           binds=[_bind(["K"], "queue_move", -1), _bind(["J"], "queue_move", 1)],
           views=("upnext",)),
    KeyRow(SEC_QUEUE, "x",     "Remove from Up Next (Up Next tab)", "Remove one",
           binds=[_bind(["x"], "queue_remove")], views=("upnext",)),
    KeyRow(SEC_QUEUE, "R",     "Shuffle what is queued (Up Next tab)", "Shuffle",
           binds=[_bind(["R"], "queue_confirm", "shuffle")], views=("upnext",)),
    KeyRow(SEC_QUEUE, "X",     "Clear the queue, keeping the current item (Up Next tab)", "Clear",
           binds=[_bind(["X"], "queue_confirm", "clear")], views=("upnext",)),

    # ── Getting around ──
    KeyRow(SEC_NAV, f"1-{len(TABS)}", "Jump directly to tab", "Tabs",
           binds=[_bind([key], "tab", i) for i, (key, _, _, _) in enumerate(TABS)]),
    KeyRow(SEC_NAV, "↑↓ / j k",  "Navigate list", "Move", key="↑↓ j k",
           binds=[_bind([curses.KEY_DOWN, "j"], "move", 1), _bind([curses.KEY_UP, "k"], "move", -1)]),
    KeyRow(SEC_NAV, "PgUp PgDn", "Jump page",
           binds=[_bind([curses.KEY_NPAGE], "page", 1), _bind([curses.KEY_PPAGE], "page", -1)]),
    KeyRow(SEC_NAV, "Home End / g G", "Jump to top / bottom", "Top / bottom", key="g G",
           binds=[_bind([curses.KEY_HOME, "g"], "edge", -1), _bind([curses.KEY_END, "G"], "edge", 1)]),
    KeyRow(SEC_NAV, "Tab",       "Focus: content, tab bar, sub-menu", "Focus tabs"),
    KeyRow(SEC_NAV, "Shift+Tab", "Focus: reverse direction"),
    KeyRow(SEC_NAV, "← →",       "Move between tabs or sub-menu items when focused"),
    KeyRow(SEC_NAV, "Esc",       "Back / close overlay / drop focus", "Back"),
    KeyRow(SEC_NAV, "Backspace / b", "Back to the podcast list (episode list)",
           binds=[_bind([curses.KEY_BACKSPACE, 127, "b"], "back")], views=("episodes",)),
    KeyRow(SEC_NAV, "t",         "Theme selector", "Theme", binds=[_bind(["t"], "themes")]),
    KeyRow(SEC_NAV, "?",         "Keymap overlay", "This help", binds=[_bind(["?"], "keys")]),
    KeyRow(SEC_NAV, "q",         "Quit (saves position)", "Quit"),
]

# The bottom bar: the few keys that matter where you are
FOOTER = {
    "podcasts": [("Enter", "open"), ("/", "search"), ("u", "unsub"), ("r", "reload")],
    "episodes": [("Enter", "play"), ("d", "desc"), ("a/A", "up next"), ("m", "played"), ("Esc", "back")],
    "queue":    [("Enter", "play"), ("d", "desc"), ("a/A", "up next"), ("m", "played"), ("s", "star")],
    "upnext":   [("Enter", "play"), ("K/J", "move"), ("x", "remove"), ("R", "shuffle"), ("X", "clear")],
    "files":    [("Enter", "play"), ("a/A", "up next"), ("m", "played"), ("x", "delete")],
    "discover": [("Enter", "subscribe"), ("/", "search"), ("Tab", "lists")],
}
FOOTER_ALWAYS = [("?", "keys"), ("q", "quit")]


def badge_width(badge):
    label, desc = badge
    return text_width(label) + text_width(desc) + 4


def fit_badges(badges, width, always=()):
    """The leading badges that fit on one line, keeping room for `always`."""
    room, out, tail = width - 1, [], []
    for b in always:
        if badge_width(b) <= room:
            tail.append(b)
            room -= badge_width(b)
    for b in badges:
        if badge_width(b) > room:
            break
        out.append(b)
        room -= badge_width(b)
    return out + tail


def help_lines(sections):
    """Lines of one overlay column: (key, text), with None text for headings."""
    lines = []
    for section in sections:
        if lines:
            lines.append(("", None))
        lines.append((section.upper(), None))
        lines += [(r.key, r.short) for r in KEYMAP if r.short and r.section == section]
    return lines


def player_height(rows):
    """Rows the player panel takes: full, without its key line, or none."""
    return 6 if rows >= 18 else 4 if rows >= 10 else 0


def keymap_markdown():
    """The keymap as Markdown tables, one per section (used for the README)."""
    out = []
    for section in SECTIONS:
        out += [f"## {section}", "", "| Key | Action |", "|-----|--------|"]
        out += [f"| `{r.label}` | {r.desc} |" for r in KEYMAP if r.desc and r.section == section]
        out.append("")
    return "\n".join(out)


class Overlay:
    """An overlay or text-entry mode that takes over the keyboard while open.

    is_open(tui)  whether it is showing
    close         PocketTUI method that dismisses it (Esc, and q unless text)
    key           PocketTUI method that receives every other key
    draw          PocketTUI method that paints it (None when drawn inline)
    text          True when it has a text field, so q types a letter
    """
    __slots__ = ("name", "is_open", "close", "key", "draw", "text")

    def __init__(self, name, is_open, close, key, draw=None, text=False):
        self.name, self.is_open, self.close = name, is_open, close
        self.key, self.draw, self.text = key, draw, text


# Top first. The first open overlay gets the keys; drawing goes bottom-up so
# that same overlay is also the one painted on top.
OVERLAYS = [
    Overlay("delete",   lambda t: t.del_file_step > 0, "_close_delete",   "_key_delete",   "_draw_delete_file_overlay"),
    Overlay("unsub",    lambda t: t.unsub_confirm,     "_close_unsub",    "_key_unsub",    "_draw_unsub_confirm_overlay"),
    Overlay("sleep",    lambda t: t.show_sleep_menu,   "_close_sleep",    "_key_sleep",    "_draw_sleep_menu_overlay"),
    Overlay("queue",    lambda t: t.queue_confirm,     "_close_queue_confirm", "_key_queue_confirm", "_draw_queue_confirm_overlay"),
    Overlay("chapters", lambda t: t.show_chapters,     "_close_chapters", "_key_chapters", "_draw_chapter_overlay"),
    Overlay("keys",     lambda t: t.show_keys,         "_close_keys",     "_key_keys",     "_draw_keymap_overlay"),
    Overlay("themes",   lambda t: t.show_themes,       "_close_themes",   "_key_themes",   "_draw_theme_overlay"),
    Overlay("search",   lambda t: t.searching,         "_close_search",   "_handle_search_key", "_draw_search_overlay", text=True),
    Overlay("discover", lambda t: t.discover_searching, "_close_discover_search", "_handle_discover_key", None, text=True),
    Overlay("desc",     lambda t: t.show_desc,         "_close_desc",     "_key_desc",     "_draw_desc_overlay"),
]

# ─────────────────────────────────────────────
# Config helpers
# ─────────────────────────────────────────────

def _read_config():
    cfg = configparser.ConfigParser()
    try:
        if CONFIG_FILE.exists():
            cfg.read(CONFIG_FILE)
    except Exception:
        pass
    return cfg


def _write_config(cfg):
    """Write config.ini atomically with mode 0600: it holds the auth token."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    fd  = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)   # also when a stale temp file was reused
        cfg.write(f)
    os.replace(tmp, CONFIG_FILE)


def load_token():
    if not CONFIG_FILE.exists():
        return None
    try:
        # Files written by older versions were world-readable
        if CONFIG_FILE.stat().st_mode & 0o077:
            os.chmod(CONFIG_FILE, 0o600)
    except Exception:
        pass
    return _read_config().get("auth", "token", fallback=None)


def save_config(email, token, uuid):
    cfg = _read_config()
    cfg["auth"] = {"email": email, "token": token, "uuid": uuid}
    _write_config(cfg)


def load_prefs():
    """Return saved UI preferences."""
    cfg = _read_config()
    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, cfg.getint("ui", key, fallback=default)))
        except Exception:
            return default
    try:
        speed = cfg.getfloat("ui", "speed")
    except Exception:
        speed = _OLD_SPEEDS[_int("speed_idx", 2, 0, len(_OLD_SPEEDS) - 1)]
    return {
        "theme":        cfg.get("ui", "theme", fallback=""),
        "speed_idx":    speed_index(speed),
        "skip_silence": _int("skip_silence", 0, 0, 3),
        "volume":       _int("volume", 100, 0, VOLUME_MAX),
        "boost":        _int("boost", 0, 0, 1),
        "autoplay":     _int("autoplay", 1, 0, 1),
    }


def save_prefs(theme, speed_idx, skip_silence, volume=100, boost=0, autoplay=1):
    try:
        cfg = _read_config()
        if not cfg.has_section("auth"):
            return  # logged out while running: do not recreate the file
        cfg["ui"] = {
            "theme":        theme,
            "speed":        str(SPEEDS[speed_idx]),
            "skip_silence": str(skip_silence),
            "volume":       str(int(volume)),
            "boost":        str(int(boost)),
            "autoplay":     str(int(autoplay)),
        }
        _write_config(cfg)
    except Exception:
        pass


def speed_key(pod, ep):
    """What a remembered speed belongs to: a podcast, or one uploaded file."""
    if (pod or {}).get("uuid") == "__files__":
        return (ep or {}).get("uuid", "")
    return (pod or {}).get("uuid", "")


def load_speed(key, default_idx):
    """Speed index remembered on this computer for a podcast or a file."""
    try:
        speed = _read_config().getfloat("rates", key or "", fallback=None)
    except Exception:
        speed = None
    return default_idx if speed is None else speed_index(speed)


def save_speed(key, speed_idx):
    try:
        cfg = _read_config()
        if not key or not cfg.has_section("auth"):
            return
        if not cfg.has_section("rates"):
            cfg.add_section("rates")
        cfg.set("rates", key, str(SPEEDS[speed_idx]))
        _write_config(cfg)
    except Exception:
        pass


def _millis(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def resume_rewind(seconds_away):
    """How far to back up when coming back: longer away, further back."""
    for limit, rewind in ((86400, 30), (3600, 20), (300, 10)):
        if seconds_away >= limit:
            return rewind
    return 0


_EXT_RE = re.compile(r"\.[A-Za-z0-9]{2,4}$")


def series_key(title):
    """(series, number) from a title like "Saga - 02 - Name", "Saga - 02",
    "Book 02 - Author - Name" or "Name Part 2", or None when it is not numbered."""
    stem  = _EXT_RE.sub("", (title or "").strip())
    parts = [x.strip() for x in stem.split(" - ")]
    # "Saga - 02 - Name": the number is its own part, the name may change.
    # Three digits at most, so that a year is not taken for a book number
    if len(parts) > 1 and re.fullmatch(r"\d{1,3}", parts[1]):
        return (parts[0].casefold(), ""), int(parts[1])
    first = re.match(r"^(.*?)(\d+)$", parts[0])
    if first and len(parts) > 1:
        author = parts[1] if len(parts) > 2 else ""
        return (first.group(1).strip().casefold(), author.casefold()), int(first.group(2))
    last = re.match(r"^(.*?\D)(\d+)$", stem)
    if last:
        return (last.group(1).strip().casefold(), ""), int(last.group(2))
    return None


def next_in_series(files, uuid):
    """The next unplayed file of the same series, or None."""
    here = next((f for f in files if f.get("uuid") == uuid), None)
    this = series_key(here.get("title")) if here else None
    if not this:
        return None
    later = []
    for f in files:
        other = series_key(f.get("title"))
        if other and other[0] == this[0] and other[1] > this[1] and not is_played(f):
            later.append((other[1], f.get("title", ""), f))
    return min(later, key=lambda x: x[:2])[2] if later else None


def resume_start(saved, status=0, away=0):
    """Where to start playback given a saved position, in seconds."""
    # The feed duration is not used to decide "already finished" here: feeds
    # often understate it (inserted ads), which would restart a long episode.
    saved = int(saved or 0)
    if status == 3 or saved < RESUME_MIN:
        return 0
    return max(0, saved - max(RESUME_REWIND, resume_rewind(away)))


def is_played(item):
    """True when a list item (episode or file) shows as played."""
    dur  = int(item.get("duration", 0) or 0)
    pos  = int(item.get("playedUpTo", 0) or 0)
    stat = int(item.get("playingStatus", 0) or 0)
    return stat == 3 or bool(dur and pos > 0 and pos >= dur - 30)


def is_finished(pos, duration):
    """True when a position is close enough to the end to count as played."""
    pos, duration = float(pos or 0), float(duration or 0)
    if duration <= 0:
        return False
    return pos >= duration - min(PLAYED_TAIL, duration / 2)


# ─────────────────────────────────────────────
# Theme system
# ─────────────────────────────────────────────

BUILTIN_THEMES = [
    ("ayu-mirage-dark",   "accent=#73d0ff\nbright_fg=#f3f4f5\nfg=#cccac2\ngreen=#d5ff80\nyellow=#ffad66\nred=#f28779"),
    ("catppuccin",        "accent=#89b4fa\nbright_fg=#cdd6f4\nfg=#9399b2\ngreen=#a6e3a1\nyellow=#f9e2af\nred=#f38ba8"),
    ("catppuccin-latte",  "accent=#1e66f5\nbright_fg=#4c4f69\nfg=#8c8fa1\ngreen=#40a02b\nyellow=#df8e1d\nred=#d20f39"),
    ("dracula",           "accent=#bd93f9\nbright_fg=#f8f8f2\nfg=#6272a4\ngreen=#50fa7b\nyellow=#f1fa8c\nred=#ff5555"),
    ("ember",             "accent=#e07040\nbright_fg=#e8d0b8\nfg=#907868\ngreen=#a08858\nyellow=#d8a050\nred=#c04848"),
    ("ethereal",          "accent=#7d82d9\nbright_fg=#ffcead\nfg=#9a96a8\ngreen=#92a593\nyellow=#E9BB4F\nred=#ED5B5A"),
    ("everforest",        "accent=#7fbbb3\nbright_fg=#d3c6aa\nfg=#7a8478\ngreen=#a7c080\nyellow=#dbbc7f\nred=#e67e80"),
    ("flexoki-light",     "accent=#205EA6\nbright_fg=#100F0F\nfg=#6F6E69\ngreen=#879A39\nyellow=#D0A215\nred=#D14D41"),
    ("gruvbox",           "accent=#7daea3\nbright_fg=#d4be98\nfg=#a89984\ngreen=#a9b665\nyellow=#d8a657\nred=#ea6962"),
    ("hackerman",         "accent=#82FB9C\nbright_fg=#ddf7ff\nfg=#8e95b8\ngreen=#4fe88f\nyellow=#50f7d4\nred=#50f872"),
    ("kanagawa",          "accent=#7e9cd8\nbright_fg=#dcd7ba\nfg=#938aa9\ngreen=#76946a\nyellow=#c0a36e\nred=#c34043"),
    ("matte-black",       "accent=#e68e0d\nbright_fg=#bebebe\nfg=#777777\ngreen=#FFC107\nyellow=#b91c1c\nred=#D35F5F"),
    ("miasma",            "accent=#78824b\nbright_fg=#c2c2b0\nfg=#666666\ngreen=#5f875f\nyellow=#b36d43\nred=#685742"),
    ("neon-blade-runner", "accent=#e8609a\nbright_fg=#b8c4d0\nfg=#758494\ngreen=#4eb8a8\nyellow=#d4a040\nred=#c85070"),
    ("nord",              "accent=#81a1c1\nbright_fg=#d8dee9\nfg=#8690a0\ngreen=#a3be8c\nyellow=#ebcb8b\nred=#bf616a"),
    ("osaka-jade",        "accent=#509475\nbright_fg=#F7E8B2\nfg=#C1C497\ngreen=#549e6a\nyellow=#459451\nred=#FF5345"),
    ("ristretto",         "accent=#f38d70\nbright_fg=#e6d9db\nfg=#948a8b\ngreen=#adda78\nyellow=#f9cc6c\nred=#fd6883"),
    ("rose-pine",         "accent=#56949f\nbright_fg=#575279\nfg=#908caa\ngreen=#286983\nyellow=#ea9d34\nred=#b4637a"),
    # Named colors are the terminal's own, so this one follows its palette
    ("terminal",          "accent=blue\nbright_fg=default\nfg=default\ngreen=green\nyellow=yellow\nred=red"),
    ("tokyo-night",       "accent=#7aa2f7\nbright_fg=#cfc9c2\nfg=#737aa2\ngreen=#9ece6a\nyellow=#e0af68\nred=#f7768e"),
    ("vantablack",        "accent=#8d8d8d\nbright_fg=#ffffff\nfg=#8d8d8d\ngreen=#b6b6b6\nyellow=#cecece\nred=#a4a4a4"),
]


def _parse_theme_toml(name, text):
    t = {"name": name, "accent": "", "bright_fg": "", "fg": "",
         "green": "", "yellow": "", "red": ""}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip("\"'")
        if key in t:
            t[key] = val
    return t


# Color names a theme can use instead of hex: the terminal's own palette
NAMED_COLORS = {
    "default": -1,
    "black":   curses.COLOR_BLACK,   "red":     curses.COLOR_RED,
    "green":   curses.COLOR_GREEN,   "yellow":  curses.COLOR_YELLOW,
    "blue":    curses.COLOR_BLUE,    "magenta": curses.COLOR_MAGENTA,
    "cyan":    curses.COLOR_CYAN,    "white":   curses.COLOR_WHITE,
}


def _hex_to_curses_color(hex_color, color_id):
    """Register a truecolor value in curses. Returns True on success."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return False
    try:
        r = int(h[0:2], 16) * 1000 // 255
        g = int(h[2:4], 16) * 1000 // 255
        b = int(h[4:6], 16) * 1000 // 255
        curses.init_color(color_id, r, g, b)
        return True
    except Exception:
        return False


_CUBE_LEVELS = (0, 95, 135, 175, 215, 255)


def _hex_to_256(hex_color):
    """Return the nearest color of the fixed xterm 256-color palette.
    Needs no palette change, so it works on every 256-color terminal."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return curses.COLOR_WHITE
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return curses.COLOR_WHITE

    def nearest(v):
        return min(range(6), key=lambda i: abs(_CUBE_LEVELS[i] - v))

    ri, gi, bi = nearest(r), nearest(g), nearest(b)
    cube      = 16 + 36 * ri + 6 * gi + bi
    cube_dist = ((r - _CUBE_LEVELS[ri]) ** 2 + (g - _CUBE_LEVELS[gi]) ** 2
                 + (b - _CUBE_LEVELS[bi]) ** 2)
    # Grayscale ramp: 232..255 are 8, 18, ... 238
    gray_i    = max(0, min(23, round(((r + g + b) / 3 - 8) / 10)))
    gray_v    = 8 + 10 * gray_i
    gray_dist = (r - gray_v) ** 2 + (g - gray_v) ** 2 + (b - gray_v) ** 2
    return 232 + gray_i if gray_dist < cube_dist else cube


def _can_redefine_colors():
    """Whether exact theme colors can be set by redefining palette entries.

    curses only reports what terminfo claims. Konsole advertises the ability
    (as xterm-256color) but ignores the request, which left themes showing the
    stock dark blues and greens of palette slots 16-24. POCKETCLI_TRUECOLOR=1
    or =0 overrides the guess for other terminals."""
    forced = os.environ.get("POCKETCLI_TRUECOLOR", "").strip().lower()
    if forced in ("0", "no", "off", "false"):
        return False
    if not (curses.can_change_color() and curses.COLORS >= 256):
        return False
    if forced in ("1", "yes", "on", "true"):
        return True
    return "KONSOLE_VERSION" not in os.environ


def _hex_to_ansi(hex_color):
    """Return the nearest ANSI curses color to a hex value."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return curses.COLOR_WHITE
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    ansi = [
        (curses.COLOR_BLACK,    0,   0,   0),
        (curses.COLOR_RED,    170,   0,   0),
        (curses.COLOR_GREEN,    0, 170,   0),
        (curses.COLOR_YELLOW, 170, 170,   0),
        (curses.COLOR_BLUE,     0,   0, 170),
        (curses.COLOR_MAGENTA, 170,  0, 170),
        (curses.COLOR_CYAN,     0, 170, 170),
        (curses.COLOR_WHITE,  170, 170, 170),
    ]
    best, best_dist = curses.COLOR_WHITE, float("inf")
    for color, cr, cg, cb in ansi:
        dist = (r - cr) ** 2 + (g - cg) ** 2 + (b - cb) ** 2
        if dist < best_dist:
            best_dist, best = dist, color
    return best


def _load_themes():
    """Load builtin themes + user themes from ~/.config/pocketcli/themes/.
    User themes override builtins with the same name."""
    themes = {}
    for name, text in BUILTIN_THEMES:
        themes[name] = _parse_theme_toml(name, text)
    if THEMES_DIR.exists():
        for f in sorted(THEMES_DIR.glob("*.toml")):
            try:
                themes[f.stem] = _parse_theme_toml(f.stem, f.read_text())
            except Exception:
                pass
    return sorted(themes.values(), key=lambda t: t["name"].lower())


# ─────────────────────────────────────────────
# Formatting helpers
# ─────────────────────────────────────────────

def fmt_dur(secs):
    if not secs:
        return "--:--"
    secs = int(secs)
    h, rem = divmod(secs, 3600)
    m, s   = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_size(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def fmt_date(iso):
    return iso[:10] if iso else ""


# Text from feeds, the API and iTunes can carry terminal control sequences.
# Escape sequences go first, whole; line breaks and tabs become one space;
# any other control character and the bidi overrides that reorder text are
# dropped. The box and bullet characters pocketcli draws are all printable.
_ANSI_RE  = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]"          # CSI: colors, cursor moves
                       r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC: titles, links
                       r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?"     # DCS, SOS, PM, APC
                       r"|\x1b[ -/]*[0-~]?")                  # any other ESC
_SPACE_RE = re.compile(r"[\t\n\r\v\f]+")
_CTRL_RE  = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean_text(text):
    """Text that is safe to hand to curses: no control characters."""
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if text.isprintable():
        return text
    text = _ANSI_RE.sub("", text)
    text = _SPACE_RE.sub(" ", text)
    return _CTRL_RE.sub("", text)


class SafeScreen:
    """A curses window whose text calls go through clean_text().

    Every other attribute goes straight to the real window, so the rest of
    the code uses it exactly like stdscr."""
    __slots__ = ("_win",)

    def __init__(self, win):
        object.__setattr__(self, "_win", win)

    def __getattr__(self, name):
        return getattr(self._win, name)

    @staticmethod
    def _clean_args(args):
        return tuple(clean_text(a) if isinstance(a, str) else a for a in args)

    def addstr(self, *args):
        """Text is cut at the right edge, so it never wraps onto the next
        line, and anything off screen is skipped instead of raising."""
        args = list(self._clean_args(args))
        try:
            if len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
                y, x = args[0], args[1]
                h, w = self._win.getmaxyx()
                if not (0 <= y < h and 0 <= x < w):
                    return None
                args[2] = clip(args[2], w - x)
            return self._win.addstr(*args)
        except curses.error:
            return None          # the bottom-right cell always raises

    def addnstr(self, *args):
        return self._win.addnstr(*self._clean_args(args))

    def insstr(self, *args):
        return self._win.insstr(*self._clean_args(args))


def clip(text, n):
    """Text cut to n terminal columns, with nothing added."""
    if text_width(text) <= n:
        return text
    used = 0
    for i, ch in enumerate(text):
        used += text_width(ch) if ch != "\ufe0f" else 0
        if used > n:
            return text[:i]
    return text


def fit_columns(right, room, drop_first=False):
    """Right-hand columns (separated by two spaces) that fit in room,
    leaving out whole columns from the end, or from the start."""
    parts = right.split("  ")
    while parts and text_width("  ".join(parts)) > room:
        parts.pop(0 if drop_first else -1)
    return "  ".join(parts)


def _char_width(ch):
    """Terminal columns one character takes: 0, 1 or 2."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text):
    """Columns a string takes in the terminal. Emoji and CJK count two, a
    combining mark or joiner none, and an emoji selector (U+FE0F) widens
    the character before it to two, as terminals draw it."""
    if not text:
        return 0
    if text.isascii():
        return len(text)
    total = prev = 0
    for ch in text:
        if ch == "\ufe0f" and prev == 1:
            total += 1
            prev = 2
            continue
        prev = _char_width(ch)
        total += prev
    return total


def trunc(text, n):
    """Text cut to fit n terminal columns, with … when something was cut."""
    text = clean_text(text)
    if not text or n <= 0:
        return ""
    if text_width(text) <= n:
        return text
    out, used = [], 0
    for ch in text:
        cw = text_width(ch) if ch != "\ufe0f" else 0
        if used + cw > n - 1:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def pad(text, n):
    """Text padded with spaces to fill n terminal columns."""
    return text + " " * max(0, n - text_width(text))


def parse_chapters(entries):
    """Chapters as mpv takes them, from a Podcasting 2.0 list. Entries with
    toc=false are not part of the table of contents and are left out."""
    out = []
    for c in entries if isinstance(entries, list) else []:
        if not isinstance(c, dict) or c.get("toc") is False:
            continue
        start = c.get("startTime")
        if isinstance(start, bool) or not isinstance(start, (int, float)) or not 0 <= start < 1e7:
            continue
        out.append({"title": clean_text(c.get("title") or "")[:200], "time": float(start)})
    return sorted(out, key=lambda c: c["time"])


CHAPTERS_MAX_BYTES = 1_000_000

_TAG_RE = re.compile(r"<[^>]+>")


def html_to_text(text):
    """Plain text from an HTML description: tags become spaces, entities
    (&amp; &#8217; &nbsp;) become their characters, runs of spaces collapse.
    Escaped tags (&lt;p&gt;) are removed too once unescaped."""
    if not text:
        return ""
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


# ─────────────────────────────────────────────
# API
# ─────────────────────────────────────────────

class AuthExpired(Exception):
    """The saved token was rejected by Pocket Casts."""

    def __str__(self):
        return "Session expired. Run 'pocketcli --logout' and log in again."


_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _norm_title(text):
    return re.sub(r"\s+", " ", (text or "")).strip().casefold()


def _unique_by_title(items):
    """Map normalized title -> item, leaving out titles that repeat.
    A title shared by two episodes identifies neither of them."""
    seen, dupes = {}, set()
    for it in items:
        key = _norm_title(it.get("title"))
        if not key:
            continue
        if key in seen:
            dupes.add(key)
        seen[key] = it
    return {k: v for k, v in seen.items() if k not in dupes}


class API:
    def __init__(self, token):
        self.token  = token
        self.client = httpx.Client(
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type":  "application/json",
                "User-Agent":    USER_AGENT,
            },
            timeout=15,
        )
        # Separate client for external APIs (no auth headers)
        self._ext = httpx.Client(
            timeout=10, follow_redirects=True, headers={"User-Agent": USER_AGENT},
        )

    # ── Internal helpers ──

    @staticmethod
    def _check(r):
        if r.status_code == 401:
            raise AuthExpired()
        r.raise_for_status()
        return r

    @staticmethod
    def _json(r):
        """Body of a successful reply as JSON; {} when it has no body, as
        POST /files answers after saving a position."""
        return r.json() if r.content.strip() else {}

    def _post(self, path, data=None):
        return self._json(self._check(self.client.post(f"{BASE_URL}{path}", json=data or {})))

    def _get(self, path):
        return self._json(self._check(self.client.get(f"{BASE_URL}{path}")))

    def _itunes_search(self, term, entity="podcast", limit=15):
        """Search iTunes catalog. Returns raw results list."""
        url = f"{ITUNES_URL}?term={urllib.parse.quote(term)}&entity={entity}&limit={limit}"
        return self._ext.get(url).json().get("results", [])

    # ── Podcast list & episodes ──

    def subscribed_podcasts(self):
        return self._post("/user/podcast/list", {"v": 1}).get("podcasts", [])

    def resolve_podcast_uuid(self, feed_url):
        """Resolve a Pocket Casts UUID from a feed URL."""
        try:
            r = self.client.post(
                f"{BASE_URL}/discover/search",
                json={"term": feed_url},
            )
            if r.status_code == 200:
                podcasts = r.json().get("podcasts", [])
                if podcasts:
                    return podcasts[0].get("uuid")
        except Exception:
            pass
        return None

    def subscribe_podcast(self, podcast_uuid):
        return self._post("/user/podcast/subscribe", {"uuid": podcast_uuid})

    def unsubscribe_podcast(self, podcast_uuid):
        return self._post("/user/podcast/unsubscribe", {"uuid": podcast_uuid})

    def podcast_feed_url(self, podcast_title):
        """Look up RSS feed URL for a podcast title via iTunes."""
        try:
            results = self._itunes_search(podcast_title, limit=5)
            want    = _norm_title(podcast_title)
            exact   = [r for r in results if _norm_title(r.get("collectionName")) == want]
            if exact or results:
                return (exact or results)[0].get("feedUrl")
        except Exception:
            pass
        return None

    def podcast_episodes_from_rss(self, feed_url, sync_data=None):
        """Parse an RSS feed and return episode dicts, merged with sync data."""
        try:
            req = urllib.request.Request(feed_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_data = resp.read()

            root    = ET.fromstring(xml_data)
            ns      = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
            channel = root.find("channel")
            if channel is None:
                return []

            sync     = sync_data or {}
            episodes = []

            for item in channel.findall("item"):
                title  = item.findtext("title", "").strip()
                guid   = item.findtext("guid", "").strip()
                pub    = item.findtext("pubDate", "")
                url_el = item.find("enclosure")
                url    = url_el.get("url", "") if url_el is not None else ""
                ch_el  = next((el for el in item if el.tag.endswith("}chapters") and el.get("url")), None)

                # Duration from itunes:duration tag
                dur_str  = item.findtext("itunes:duration", "", ns).strip()
                duration = 0
                if dur_str:
                    parts = dur_str.split(":")
                    try:
                        if len(parts) == 3:
                            duration = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                        elif len(parts) == 2:
                            duration = int(parts[0]) * 60 + int(parts[1])
                        else:
                            duration = int(parts[0])
                    except Exception:
                        pass

                # Pub date to ISO
                pub_iso = sort_key = ""
                if pub:
                    try:
                        when    = parsedate_to_datetime(pub)
                        pub_iso = when.strftime("%Y-%m-%d")
                        if when.tzinfo:
                            when = when.astimezone(timezone.utc)
                        sort_key = when.strftime("%Y-%m-%dT%H:%M:%SZ")
                    except Exception:
                        pub_iso = pub[:10]

                # Description - strip HTML
                desc_raw = (
                    item.findtext("itunes:summary", "", ns) or
                    item.findtext("description", "") or ""
                ).strip()
                desc = html_to_text(desc_raw)

                ep = {
                    "sortKey":       sort_key,
                    "chaptersUrl":   ch_el.get("url") if ch_el is not None else "",
                    "title":         title,
                    "uuid":          guid,
                    "url":           url,
                    "duration":      duration,
                    "publishedAt":   pub_iso,
                    "description":   desc,
                    "playedUpTo":    sync.get(guid, {}).get("playedUpTo", 0),
                    "playingStatus": sync.get(guid, {}).get("playingStatus", 0),
                }
                episodes.append(ep)

            return episodes
        except Exception:
            return []

    @staticmethod
    def sort_newest(episodes):
        """Newest first, whatever order the feed lists them in. Episodes
        without a readable date go last, in feed order."""
        def _key(ep):
            when = ep.get("published") or ep.get("sortKey") or ep.get("publishedAt") or ""
            return when if re.match(r"\d{4}-\d{2}-\d{2}", when) else ""
        episodes.sort(key=_key, reverse=True)
        return episodes

    def podcast_cache_episodes(self, podcast_uuid):
        """Episode list from the public Pocket Casts cache, with real UUIDs."""
        r = self._ext.get(f"{CACHE_URL}/podcast/full/{podcast_uuid}")
        r.raise_for_status()
        return (r.json().get("podcast") or {}).get("episodes") or []

    @staticmethod
    def attach_real_uuids(episodes, cache_eps):
        """Give RSS episodes their Pocket Casts UUID.

        An RSS item only carries the publisher's guid, and Pocket Casts does
        not know an episode by that, so syncing with it does nothing. Match by
        audio URL first, then by a title that is unique on both sides. The
        guid is kept under "guid". Episodes left unmatched are flagged
        "unresolved" so the player can say their progress will not sync."""
        by_url   = {c.get("url"): c for c in cache_eps if c.get("url")}
        by_title = _unique_by_title(cache_eps)
        own      = _unique_by_title(episodes)
        for ep in episodes:
            match = by_url.get(ep.get("url"))
            if not match:
                key = _norm_title(ep.get("title"))
                if own.get(key) is ep:
                    match = by_title.get(key)
            ep["guid"] = ep.get("uuid", "")
            if match and match.get("uuid"):
                ep["uuid"] = match["uuid"]
                if match.get("published"):
                    ep["published"] = match["published"]   # full timestamp, for Up Next
                if not ep.get("duration"):
                    ep["duration"] = int(match.get("duration") or 0)
                ep.pop("unresolved", None)
            else:
                ep["unresolved"] = True
        return episodes

    def user_episode_states(self, podcast_uuid):
        """Per-episode sync state for one podcast, keyed by episode UUID."""
        eps = self._post("/user/podcast/episodes", {"uuid": podcast_uuid}).get("episodes", [])
        return {e.get("uuid"): e for e in eps if e.get("uuid")}

    def podcast_episodes(self, podcast_uuid, podcast_title="", feed_url=None):
        """Fetch episodes via RSS (for descriptions) and the Pocket Casts cache
        (for real UUIDs), then merge in the listening state."""
        try:
            cache_eps = self.podcast_cache_episodes(podcast_uuid)
        except Exception:
            cache_eps = []

        episodes = self.podcast_episodes_from_rss(feed_url) if feed_url else []
        if not episodes and podcast_title:
            # The stored URL is often the show's website, not its feed
            looked_up = self.podcast_feed_url(podcast_title)
            if looked_up and looked_up != feed_url:
                feed_url = looked_up
                episodes = self.podcast_episodes_from_rss(feed_url)

        if episodes and cache_eps:
            self.attach_real_uuids(episodes, cache_eps)
            if all(ep.get("unresolved") for ep in episodes):
                # Nothing lines up: the title lookup found another show's feed
                episodes = []

        if not episodes:
            if cache_eps:
                # No usable feed: the cache alone is enough to list and play
                episodes = [{
                    "title":         c.get("title", ""),
                    "uuid":          c.get("uuid", ""),
                    "url":           c.get("url", ""),
                    "duration":      int(c.get("duration") or 0),
                    "publishedAt":   (c.get("published") or "")[:10],
                    "published":     c.get("published") or "",
                    "description":   "",
                    "playedUpTo":    0,
                    "playingStatus": 0,
                } for c in cache_eps]
            elif not feed_url:
                return self._post("/user/podcast/episodes", {
                    "uuid": podcast_uuid, "page": 0, "sort": 3,
                }).get("episodes", [])
            else:
                return []

        self.sort_newest(episodes)
        self.merge_states(podcast_uuid, episodes)
        return episodes

    def merge_states(self, podcast_uuid, episodes):
        """Copy playedUpTo / playingStatus onto episodes, by UUID when we have
        it and by unique title otherwise."""
        def _apply(ep, src):
            ep["playedUpTo"]    = src.get("playedUpTo", 0) or 0
            ep["playingStatus"] = src.get("playingStatus", 0) or 0
            ep["starred"]       = bool(src.get("starred"))

        try:
            states = self.user_episode_states(podcast_uuid)
            for ep in episodes:
                if ep.get("uuid") in states:
                    _apply(ep, states[ep["uuid"]])
        except AuthExpired:
            raise
        except Exception:
            pass

        try:
            # Only this podcast's items: titles like "Episode 1" repeat across shows
            in_prog  = [e for e in self.in_progress()
                        if (e.get("podcastUuid") or e.get("podcast_uuid")
                            or e.get("podcast") or podcast_uuid) == podcast_uuid]
            by_uuid  = {e.get("uuid"): e for e in in_prog if e.get("uuid")}
            by_title = _unique_by_title(in_prog)
            own      = _unique_by_title(episodes)
            for ep in episodes:
                match = by_uuid.get(ep.get("uuid"))
                if not match:
                    key = _norm_title(ep.get("title"))
                    if own.get(key) is ep:
                        match = by_title.get(key)
                if match:
                    _apply(ep, match)
        except AuthExpired:
            raise
        except Exception:
            pass

    # ── Chapters ──

    def _fetch_chapters_file(self, url):
        """A Podcasting 2.0 chapters file. The address comes from a feed."""
        if not str(url).lower().startswith(("http://", "https://")):
            return []
        body = b""
        with self._ext.stream("GET", url) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > CHAPTERS_MAX_BYTES:
                    return []
        data = json.loads(body)
        return parse_chapters(data.get("chapters") if isinstance(data, dict) else None)

    def episode_chapters(self, podcast_uuid, episode):
        """Chapters published apart from the audio, [] when there are none.

        A feed listing already has the file's address. Anything else (Up Next,
        In Progress) asks the show notes the Pocket Casts apps read."""
        try:
            url = episode.get("chaptersUrl")
            if not url and _UUID_RE.fullmatch(podcast_uuid or ""):
                r = self._ext.get(f"{CACHE_URL}/mobile/show_notes/full/{podcast_uuid}")
                r.raise_for_status()
                entry = next((e for e in (r.json().get("podcast") or {}).get("episodes") or []
                              if e.get("uuid") == episode.get("uuid")), {})
                inline = parse_chapters(entry.get("chapters"))
                if inline:
                    return inline
                url = entry.get("chapters_url")
            return self._fetch_chapters_file(url) if url else []
        except Exception:
            return []

    # ── Queue endpoints ──

    def in_progress(self):
        return self._post("/user/in_progress").get("episodes", [])

    def new_releases(self):
        return self._post("/user/new_releases").get("episodes", [])

    def starred(self):
        return self._post("/user/starred").get("episodes", [])

    def history(self):
        """Listening history, most recent first."""
        return self._post("/user/history").get("episodes", [])

    def set_star(self, podcast_uuid, episode_uuid, star, status):
        """Star or unstar an episode.

        /sync/update_episode refuses a star without a status or a position,
        so the episode's current status goes with it: sending 1 would mark a
        played or started episode as unplayed."""
        if not (_UUID_RE.fullmatch(podcast_uuid or "") and _UUID_RE.fullmatch(episode_uuid or "")):
            return "Pocket Casts does not list this episode"
        try:
            self._post("/sync/update_episode", {
                "uuid": episode_uuid, "podcast": podcast_uuid,
                "star": 1 if star else 0, "status": int(status) if status in (1, 2, 3) else 1,
            })
        except Exception as e:
            return self._err(e)
        return None

    # ── Up Next ──

    @staticmethod
    def up_next_episode(pod_uuid, ep, url=None):
        """The episode object the Up Next calls expect, or None.

        The server stores whatever it is sent: an episode with an empty uuid
        is accepted and then breaks reading the queue. So nothing incomplete
        is ever sent, and both ids must look like Pocket Casts UUIDs."""
        if ep.get("unresolved"):
            return None
        published = ep.get("published") or ep.get("publishedAt") or ""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
            published += "T00:00:00Z"
        payload = {
            "uuid":      ep.get("uuid"),
            "title":     ep.get("title"),
            "url":       ep.get("url") or ep.get("streamUrl") or url,
            "podcast":   pod_uuid,
            "published": published,
        }
        if not all(isinstance(v, str) and v.strip() for v in payload.values()):
            return None
        if not (_UUID_RE.fullmatch(payload["uuid"]) and _UUID_RE.fullmatch(payload["podcast"])):
            return None
        return payload

    def up_next_list(self):
        """The Up Next queue in order, first item = what is current."""
        try:
            data = self._post("/up_next/list",
                              {"version": 2, "model": "webplayer", "showPlayStatus": True})
        except httpx.HTTPStatusError:
            # The play-status variant fails if the queue holds a broken entry
            data = self._post("/up_next/list", {"version": 2})
        eps = [e for e in data.get("episodes") or [] if isinstance(e, dict) and e.get("uuid")]
        # The listening state comes in its own list, not on the episodes
        states = {s.get("uuid"): s for s in data.get("episodeSync") or [] if isinstance(s, dict)}
        for ep in eps:
            state = states.get(ep["uuid"]) or {}
            for key in ("playedUpTo", "playingStatus", "duration"):
                if state.get(key) and not ep.get(key):
                    ep[key] = state[key]
        return eps

    def up_next_replace(self, arrange):
        """Rewrite Up Next in one call, as the apps do.

        arrange gets the queue as the server holds it right now and returns it
        in the wanted order. Working from a fresh read means an item added on
        the phone a moment ago is not lost. Returns None or an error."""
        try:
            data    = self._post("/up_next/list", {"version": 2})
            current = data.get("episodes") or []
            if not all(isinstance(e, dict) and e.get("uuid") for e in current):
                return "the queue could not be read completely"
            wanted = arrange(list(current))
            if [e["uuid"] for e in wanted] == [e["uuid"] for e in current]:
                return None
            now = int(time.time() * 1000)
            keys = ("uuid", "title", "url", "podcast", "published")
            self._post("/up_next/sync", {
                "deviceTime": now, "version": "2",
                "upNext": {
                    "serverModified": int(data.get("serverModified") or 0),
                    "changes": [{"action": 5, "modified": now,
                                 "episodes": [{k: e.get(k) for k in keys} for e in wanted]}],
                },
            })
        except Exception as e:
            return self._err(e)
        return None

    def up_next_add(self, where, payload):
        """where: "now" (make current), "next" or "last". Returns None or an error."""
        if where not in ("now", "next", "last") or not payload:
            return "nothing to add"
        try:
            self._post(f"/up_next/play_{where}", {"version": 2, "episode": payload})
        except Exception as e:
            return self._err(e)
        return None

    def history_add(self, payload):
        """Record a play in the listening history, as the apps do when an
        episode starts. payload is what up_next_episode() returns."""
        if not payload:
            return "nothing to record"
        data = {"action": 1, "podcast": payload["podcast"], "episode": payload["uuid"],
                "title": payload["title"], "url": payload["url"]}
        if payload.get("published"):
            data["published"] = payload["published"]
        try:
            self._post("/history/do", data)
        except Exception as e:
            return self._err(e)
        return None

    def up_next_remove(self, uuids):
        uuids = [u for u in uuids if isinstance(u, str) and _UUID_RE.fullmatch(u)]
        if not uuids:
            return "nothing to remove"
        try:
            self._post("/up_next/remove", {"version": 2, "uuids": uuids})
        except Exception as e:
            return self._err(e)
        return None

    # ── Curated lists ──

    def curated_list(self, mode):
        r = self._ext.get(f"{LISTS_URL}/{mode}.json")
        r.raise_for_status()
        return r.json().get("podcasts", [])

    # ── Search ──

    def search_podcasts(self, query):
        """Search podcasts via iTunes. Returns normalized list of dicts."""
        try:
            return [
                {
                    "uuid":       str(p.get("collectionId", "")),
                    "title":      p.get("collectionName", ""),
                    "author":     p.get("artistName", ""),
                    "feedUrl":    p.get("feedUrl", ""),
                    "artworkUrl": p.get("artworkUrl60", ""),
                }
                for p in self._itunes_search(query)
            ]
        except Exception:
            return []

    # ── Files / audiobooks ──

    def files(self):
        return self._get("/files?include_bookmarks=true").get("files", [])

    def file_info(self, file_uuid):
        return self._get(f"/files/{file_uuid}")

    def files_usage(self):
        """(bytes used, bytes available) of the cloud storage."""
        data = self._get("/files/usage")
        return int(data.get("usedSize") or 0), int(data.get("totalSize") or 0)

    @staticmethod
    def up_next_file(file):
        """An uploaded file as an Up Next entry, the way the server holds it:
        under a fixed podcast id and with no address. None if incomplete."""
        uuid, title, published = file.get("uuid"), file.get("title"), file.get("published")
        if not (_UUID_RE.fullmatch(uuid or "") and title and published):
            return None
        return {"uuid": uuid, "title": title, "url": "",
                "podcast": FILE_PODCAST_UUID, "published": published}

    def upload_file(self, path, title, content_type, duration, progress=None):
        """Upload one file to the cloud the way the apps do: ask for an
        address, send the bytes there, then wait until Pocket Casts has it."""
        file_uuid = str(uuidlib.uuid4())
        size      = os.path.getsize(path)
        url = self._post("/files/upload/request", {
            "uuid": file_uuid, "title": title, "colour": 0,
            "contentType": content_type, "duration": int(duration),
        }).get("url")
        if not url:
            raise RuntimeError("Pocket Casts gave no upload address")

        def _chunks():
            sent = 0
            with open(path, "rb") as f:
                while chunk := f.read(256 * 1024):
                    yield chunk
                    sent += len(chunk)
                    if progress:
                        progress(sent, size)

        # A client of its own: the storage address must not get our token
        with httpx.Client(timeout=httpx.Timeout(30, write=300, read=300)) as client:
            client.put(url, content=_chunks(), headers={
                "Content-Type": content_type, "Content-Length": str(size),
            }).raise_for_status()

        for _ in range(30):
            if self._get(f"/files/upload/status/{file_uuid}").get("success"):
                return file_uuid
            time.sleep(2)
        raise RuntimeError("sent, but Pocket Casts has not confirmed it yet")

    def file_stream_url(self, file_uuid):
        return self._get(f"/files/play/{file_uuid}").get("url")

    # ── Episode streaming ──

    def episode_stream_url(self, podcast_uuid, episode_uuid):
        try:
            r = self.client.get(
                f"{BASE_URL}/podcasts/episode/stream/url",
                params={"podcast": podcast_uuid, "episode": episode_uuid},
            )
            if r.status_code == 200:
                return r.json().get("url")
        except Exception:
            pass
        # Fallback: direct episode endpoint
        try:
            ep = self.client.get(
                f"{BASE_URL}/podcasts/episode",
                params={"podcast": podcast_uuid, "episode": episode_uuid},
            )
            if ep.status_code == 200:
                return ep.json().get("url") or ep.json().get("streamUrl")
        except Exception:
            pass
        return None

    # ── Sync ──

    # The sync calls return None on success or a short error message. They
    # never raise: a failed sync must not interrupt playback, but the caller
    # shows the message instead of losing progress silently.

    @staticmethod
    def _err(e):
        if isinstance(e, httpx.HTTPStatusError):
            return f"HTTP {e.response.status_code}"
        return str(e) or e.__class__.__name__

    def sync_episode(self, podcast_uuid, episode_uuid, position_secs):
        """Push playback position to Pocket Casts.

        The endpoint is /sync/update_episode and the episode goes in "uuid".
        (/sync/update_episode_position does not exist: it answered 404, which
        older versions swallowed, so episode progress never reached the server.)"""
        try:
            self._post("/sync/update_episode", {
                "uuid":     episode_uuid,
                "podcast":  podcast_uuid,
                "position": int(position_secs),
                "status":   2,
            })
        except Exception as e:
            return self._err(e)
        return None

    def sync_file(self, file_uuid, position_secs, status=2):
        """Push file playback position to Pocket Casts."""
        try:
            self._post("/files", {"files": [{
                "uuid":          file_uuid,
                "playedUpTo":    int(position_secs),
                "playingStatus": status,
            }]})
        except Exception as e:
            return self._err(e)
        return None

    def delete_file(self, file_uuid):
        """Delete a file from Pocket Casts cloud storage."""
        self._check(self.client.delete(f"{BASE_URL}/files/{file_uuid}"))

    def mark_played(self, podcast_uuid, episode_uuid):
        try:
            self._post("/sync/update_episode", {
                "uuid":    episode_uuid,
                "podcast": podcast_uuid,
                "status":  3,
            })
        except Exception as e:
            return self._err(e)
        return None


    def mark_unplayed(self, podcast_uuid, episode_uuid):
        try:
            self._post("/sync/update_episode", {
                "uuid":     episode_uuid,
                "podcast":  podcast_uuid,
                "position": 0,
                "status":   1,
            })
        except Exception as e:
            return self._err(e)
        return None


# ─────────────────────────────────────────────
# MPV IPC
# ─────────────────────────────────────────────

class MPV:
    """Owns one mpv process and talks to it over its JSON IPC socket.

    Playback state is read once per UI tick by poll() and cached, so drawing
    never waits on the socket, and a reply that goes missing keeps the last
    good value instead of reporting position 0."""

    def __init__(self):
        self.sock = None
        self.proc = None
        self.path = None
        self._id   = 0
        self._gen  = 0      # bumped by launch() and quit(); a stale launch gives up
        self._buf  = b""
        self._lock = threading.RLock()
        self._reset_state()

    def _reset_state(self, pos=0.0):
        self.pos      = float(pos or 0)
        self.dur      = 0.0
        self.paused   = False
        self.chapter  = 0
        self.chapters = []
        self.end_reason = None   # why mpv said playback ended: "eof", "stop", ...
        self._tick    = 0

    @staticmethod
    def _kill(proc, path):
        try:
            proc.kill()
            proc.wait(timeout=1)
        except Exception:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass

    def launch(self, url, speed=1.0, start_pos=0, skip_silence=0, title="",
               volume=100, mute=False, boost=False):
        """Start mpv and connect to it. Safe to call from a worker thread: a
        quit() or a newer launch() makes this one clean up and return False."""
        with self._lock:
            self._gen += 1
            gen = self._gen
            old = (self.proc, self.sock, self.path)
        if old[0]:
            # Normally quit() ran first; never leave a previous mpv behind
            self._kill(old[0], old[2] or "")
        self._teardown(*old)
        # One socket per process and per launch, so two pocketcli instances
        # (or two quick launches) never talk to each other's mpv
        path = os.path.join(_runtime_dir(), f"pocketcli-mpv-{os.getpid()}-{gen}.sock")
        try:
            os.unlink(path)
        except OSError:
            pass

        cmd = [
            "mpv", "--no-video",
            f"--input-ipc-server={path}",
            "--really-quiet",
            f"--speed={speed}",
            f"--volume-max={VOLUME_MAX}",
            f"--volume={int(volume)}",
        ]
        if mute:
            cmd += ["--mute=yes"]
        if start_pos and int(start_pos) > 0:
            cmd += [f"--start={int(start_pos)}"]
        if title:
            cmd += [f"--force-media-title={title}"]

        af = audio_filters(skip_silence, boost)
        if af:
            cmd += [f"--af={af}"]

        # "--" ends the options: a URL from a feed is never read as a flag
        cmd += ["--", url]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return False

        with self._lock:
            if gen != self._gen:
                self._kill(proc, path)
                return False
            self.proc, self.path, self.sock, self._buf = proc, path, None, b""
            self._reset_state(start_pos)

        for _ in range(40):
            if proc.poll() is not None:
                break
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(path)
            except OSError:
                sock.close()
                with self._lock:
                    if gen != self._gen:
                        self._kill(proc, path)
                        return False
                time.sleep(0.1)
                continue
            with self._lock:
                if gen != self._gen:
                    sock.close()
                    self._kill(proc, path)
                    return False
                self.sock = sock
            return True

        # Never connected: do not leave an mpv we cannot control
        self._kill(proc, path)
        with self._lock:
            if gen == self._gen:
                self.proc = self.path = None
        return False

    def _cmd(self, cmd, timeout=0.5):
        """Send one command and return its reply data, or None.

        mpv also writes event lines on the same socket at any time, so this
        reads until the line carrying our request_id arrives, keeping any
        leftover bytes for the next call."""
        with self._lock:
            sock = self.sock
            if not sock:
                return None
            self._id += 1
            rid = self._id
            try:
                sock.settimeout(timeout)
                sock.sendall((json.dumps({"command": cmd, "request_id": rid}) + "\n").encode())
                deadline = time.time() + timeout
                while True:
                    while b"\n" in self._buf:
                        line, self._buf = self._buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        try:
                            resp = json.loads(line)
                        except ValueError:
                            continue
                        self._note_event(resp)
                        if resp.get("request_id") == rid:
                            if resp.get("error", "success") != "success":
                                return None
                            return resp.get("data")
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        return None
                    sock.settimeout(remaining)
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise OSError("mpv closed the socket")
                    self._buf += chunk
            except socket.timeout:
                return None
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                if self.sock is sock:
                    self.sock = None
                return None

    def _note_event(self, msg):
        if isinstance(msg, dict) and msg.get("event") == "end-file":
            self.end_reason = msg.get("reason")

    def _drain_events(self, sock):
        """Read what mpv wrote before exiting, for the reason it gave."""
        with self._lock:
            try:
                sock.settimeout(0.2)
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    self._buf += chunk
            except OSError:
                pass
            for line in self._buf.split(b"\n"):
                try:
                    self._note_event(json.loads(line))
                except ValueError:
                    pass

    def poll(self):
        """Refresh the cached playback state. Called once per UI tick."""
        if not self.sock or not self.is_running():
            return
        pos = self._cmd(["get_property", "time-pos"])
        if not isinstance(pos, (int, float)) or isinstance(pos, bool):
            return  # slow or closing: keep the last good values this tick
        self.pos = float(pos)
        paused = self._cmd(["get_property", "pause"])
        if isinstance(paused, bool):
            self.paused = paused
        if self._tick % 10 == 0:
            dur = self._cmd(["get_property", "duration"])
            if isinstance(dur, (int, float)) and not isinstance(dur, bool):
                self.dur = float(dur)
            ch = self._cmd(["get_property", "chapter"])
            self.chapter = ch if isinstance(ch, int) and not isinstance(ch, bool) else 0
            chapters = self._cmd(["get_property", "chapter-list"])
            self.chapters = chapters if isinstance(chapters, list) else []
        self._tick += 1

    # Cached properties (see poll)
    def get_position(self):      return self.pos
    def get_duration(self):      return self.dur
    def get_paused(self):        return self.paused
    def get_chapter(self):       return self.chapter
    def get_chapter_list(self):  return self.chapters

    # Commands
    def next_chapter(self):
        self._cmd(["add", "chapter",  1]); self._tick = 0
    def prev_chapter(self):
        self._cmd(["add", "chapter", -1]); self._tick = 0
    def seek(self, secs):
        self._cmd(["seek", secs, "relative"])
    def seek_to(self, position):
        self._cmd(["seek", position, "absolute"])
    def set_chapter(self, index):
        self._cmd(["set_property", "chapter", index]); self._tick = 0
    def set_speed(self, s):
        self._cmd(["set_property", "speed", s])

    def pause_toggle(self):
        self._cmd(["cycle", "pause"])
        paused = self._cmd(["get_property", "pause"])
        if isinstance(paused, bool):
            self.paused = paused

    def pause(self):
        """Pause (unlike pause_toggle, never resumes an already paused player)."""
        self._cmd(["set_property", "pause", True])
        self.paused = True

    def set_filters(self, skip_silence, boost):
        """Apply skip silence and voice boost to the running mpv right away."""
        self._cmd(["af", "set", audio_filters(skip_silence, boost)])

    def add_chapters(self, chapters, gen, wait=20):
        """Give the loaded file these chapters unless it has its own.
        gen is the launch they belong to. Call from a worker thread."""
        deadline = time.time() + wait
        while gen == self._gen and time.time() < deadline:
            # mpv replaces the chapter list when the file loads, so wait for it
            if self._cmd(["get_property", "duration"]) is not None:
                with self._lock:
                    if gen == self._gen and self._cmd(["get_property", "chapter-list"]) == []:
                        self._cmd(["set_property", "chapter-list", chapters])
                        self._tick = 0
                return
            time.sleep(0.2)

    def set_volume(self, volume):
        self._cmd(["set_property", "volume", volume])

    def set_mute(self, mute):
        self._cmd(["set_property", "mute", bool(mute)])

    def _teardown(self, proc, sock, path):
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
        with self._lock:
            if self.proc is proc:
                self.proc = None
            if self.sock is sock:
                self.sock = None
            if self.path == path:
                self.path = None
            self._buf = b""

    def quit(self):
        with self._lock:
            self._gen += 1   # cancels a launch() still waiting to connect
            proc, sock, path = self.proc, self.sock, self.path
        if sock:
            self._cmd(["quit"], timeout=0.3)
        if proc:
            try:
                if not sock:
                    proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                self._kill(proc, path or "")
        self._teardown(proc, sock, path)

    def reap(self):
        """Clean up after mpv exited by itself. Returns its exit code."""
        with self._lock:
            proc, sock, path = self.proc, self.sock, self.path
        code = proc.poll() if proc else None
        if sock:
            self._drain_events(sock)
        self._teardown(proc, sock, path)
        return code

    def is_running(self):
        proc = self.proc
        return proc is not None and proc.poll() is None

    def has_exited(self):
        """True when an mpv we started has ended and was not cleaned up yet."""
        proc = self.proc
        return proc is not None and proc.poll() is not None

# ─────────────────────────────────────────────
# Login screen
# ─────────────────────────────────────────────

# Login screen ASCII art
_POCKET_ART = [
    r"██████╗  ██████╗  ██████╗██╗  ██╗███████╗████████╗",
    r"██╔══██╗██╔═══██╗██╔════╝██║ ██╔╝██╔════╝╚══██╔══╝",
    r"██████╔╝██║   ██║██║     █████╔╝ █████╗     ██║   ",
    r"██╔═══╝ ██║   ██║██║     ██╔═██╗ ██╔══╝     ██║   ",
    r"██║     ╚██████╔╝╚██████╗██║  ██╗███████╗   ██║   ",
]
_CLI_ART = [
    r" ██████╗██╗     ██╗",
    r"██╔════╝██║     ██║",
    r"██║     ██║     ██║",
    r"██║     ██║     ██║",
    r"╚██████╗███████╗██║",
]
_TAGLINES = [
    "the unofficial pocket casts terminal client.",
    "your pocket casts. your terminal.",
    "no browser. no electron. just audio.",
    "pocket casts... a bit different.",
    "pocket casts, without leaving the terminal.",
]


def curses_login(stdscr):
    """Full-screen login UI with ASCII art header and blinking cursor.

    Flow:
      1. Draw POCKET (orange) + CLI (green) ASCII art, tagline, separator.
      2. Blink '█' cursor at the end of the last CLI art line until any key
         is pressed - that keypress is discarded (it is not part of the email).
      3. Show Email / Password prompts and collect credentials.
      4. POST to Pocket Casts login endpoint and save the token.

    Returns:
        (token, None)  on success
        (None, error)  on failure
    """
    # ── Color pairs ──────────────────────────────────────────────────────────
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_RED,   -1)   # POCKET - warm red/orange
    curses.init_pair(2, curses.COLOR_GREEN, -1)   # CLI - matrix green
    curses.init_pair(3, curses.COLOR_WHITE, -1)   # tagline / separator

    curses.curs_set(0)    # hide text cursor during art phase
    curses.noecho()
    stdscr.clear()

    h, w     = stdscr.getmaxyx()
    tagline  = random.choice(_TAGLINES)

    # ── Layout math ──────────────────────────────────────────────────────────
    # Total art height: POCKET rows + CLI rows
    art_rows  = len(_POCKET_ART) + len(_CLI_ART)
    # Full block: art + blank + tagline + blank + separator + blank + email + blank + password
    block_h   = art_rows + 1 + 1 + 1 + 1 + 1 + 1 + 1 + 1
    top       = max(1, (h - block_h) // 2)

    # Horizontal anchor: center the wider POCKET block
    art_w     = len(_POCKET_ART[0])
    cx        = max(0, (w - art_w) // 2)

    # CLI and cursor share the same left anchor as POCKET
    cli_cx    = cx

    # Row positions (computed once, reused everywhere)
    pocket_rows = [top + i for i in range(len(_POCKET_ART))]
    cli_start   = top + len(_POCKET_ART)
    cli_rows    = [cli_start + i for i in range(len(_CLI_ART))]
    cursor_row  = cli_rows[-1]                    # last CLI art row
    cursor_col  = cli_cx + len(_CLI_ART[0])       # immediately right of last char
    tagline_row = cli_rows[-1] + 2
    sep_row     = tagline_row + 2
    email_row   = sep_row + 2
    pass_row    = email_row + 2

    # ── Static draw ──────────────────────────────────────────────────────────
    def draw_static():
        stdscr.clear()

        # POCKET in orange/red bold
        for i, line in enumerate(_POCKET_ART):
            try:
                stdscr.addstr(pocket_rows[i], cx, line,
                              curses.color_pair(1) | curses.A_BOLD)
            except Exception:
                pass

        # CLI in matrix green bold, left-aligned with POCKET
        for i, line in enumerate(_CLI_ART):
            try:
                stdscr.addstr(cli_rows[i], cli_cx, line,
                              curses.color_pair(2) | curses.A_BOLD)
            except Exception:
                pass

        # Tagline - centered horizontally
        try:
            tl_col = max(0, (w - len(tagline)) // 2)
            stdscr.addstr(tagline_row, tl_col, tagline, curses.color_pair(3))
        except Exception:
            pass

        # Separator - same width and left edge as POCKET
        try:
            stdscr.addstr(sep_row, cx, "─" * min(art_w, w - cx),
                          curses.color_pair(3))
        except Exception:
            pass

        # "press any key" hint below separator
        hint = "press any key to continue"
        try:
            stdscr.addstr(sep_row + 1, cx, hint, curses.color_pair(3))
        except Exception:
            pass

        stdscr.refresh()

    draw_static()

    # ── Blinking cursor ───────────────────────────────────────────────────────
    # Runs in a daemon thread; stopped the moment the user presses any key.
    stop_blink = threading.Event()

    def _blink():
        visible = True
        while not stop_blink.is_set():
            char = "█" if visible else " "
            try:
                stdscr.addstr(cursor_row, cursor_col, char,
                              curses.color_pair(2) | curses.A_BOLD)
                stdscr.refresh()
            except Exception:
                pass
            visible = not visible
            stop_blink.wait(0.5)

    blink_thread = threading.Thread(target=_blink, daemon=True)
    blink_thread.start()

    # Block until any key to stop the blink animation.
    # We save the key in case it is a printable character (first letter of email).
    stdscr.nodelay(False)
    first_key = stdscr.getch()

    # Stop blink, erase cursor and hint
    stop_blink.set()
    blink_thread.join()
    try:
        stdscr.addstr(cursor_row, cursor_col, " ")
    except Exception:
        pass
    try:
        stdscr.addstr(sep_row + 1, cx, " " * 30)
    except Exception:
        pass

    # ── Credential input ──────────────────────────────────────────────────────
    curses.curs_set(1)
    curses.echo()

    try:
        stdscr.addstr(email_row, cx, "Email    : ", curses.color_pair(1))
    except Exception:
        pass
    stdscr.refresh()

    # If the first key was a printable char, display it and prepend to input
    prefix = ""
    if 32 <= first_key <= 126:
        prefix = chr(first_key)
        try:
            stdscr.addstr(email_row, cx + 11, prefix)
        except Exception:
            pass
        stdscr.refresh()

    rest  = stdscr.getstr(email_row, cx + 11 + len(prefix), 60 - len(prefix)).decode().strip()
    email = (prefix + rest).strip()

    curses.noecho()   # hide password characters

    try:
        stdscr.addstr(pass_row, cx, "Password : ", curses.color_pair(1))
    except Exception:
        pass
    stdscr.refresh()
    password = stdscr.getstr(pass_row, cx + 11, 60).decode().strip()

    # ── Authenticate - retry loop ─────────────────────────────────────────────
    while True:
        curses.curs_set(0)
        try:
            stdscr.addstr(pass_row + 2, cx, "Authenticating...          ", curses.color_pair(2))
        except Exception:
            pass
        stdscr.refresh()

        try:
            r = httpx.post(
                f"{BASE_URL}/user/login",
                json={"email": email, "password": password, "scope": "webplayer"},
                timeout=10,
            )
            r.raise_for_status()
            data  = r.json()
            token = data.get("token")
            if not token:
                raise ValueError("No token in response")
            save_config(email, token, data.get("uuid", ""))
            return token, None

        except Exception as e:
            # Show error and let user retry password
            err_msg = "Invalid credentials. Try again." if "401" in str(e) else f"Error: {e}"
            try:
                stdscr.addstr(pass_row + 2, cx, f"  {err_msg[:art_w - 2]}  ",
                              curses.color_pair(1) | curses.A_BOLD)
            except Exception:
                pass
            stdscr.refresh()

            # Clear password field and retry
            try:
                stdscr.addstr(pass_row, cx, "Password : " + " " * 60,
                              curses.color_pair(1))
            except Exception:
                pass
            stdscr.refresh()
            curses.curs_set(1)
            curses.noecho()
            password = stdscr.getstr(pass_row, cx + 11, 60).decode().strip()


# ─────────────────────────────────────────────
# TUI
# ─────────────────────────────────────────────

class PocketTUI:

    # View identifiers
    VIEW_PODCASTS = "podcasts"
    VIEW_EPISODES = "episodes"
    VIEW_QUEUE    = "queue"      # in_progress | new | starred | up_next | history
    VIEW_FILES    = "files"
    VIEW_DISCOVER = "discover"

    # Focus levels
    FOCUS_CONTENT = 0   # list navigation (default)
    FOCUS_TABBAR  = 1   # top tab bar
    FOCUS_SUBMENU = 2   # discover mode bar

    # Color pair semantics (applied by _apply_theme)
    # 1=accent  2=active/green  3=info/yellow  4=normal
    # 5=selection  6=header  7=error  8=subtitle/dim

    def __init__(self, stdscr, api):
        self.scr = SafeScreen(stdscr)
        self.api = api
        self.mpv = MPV()

        # ── Navigation state ──
        self.view       = self.VIEW_PODCASTS
        self.podcasts   = []
        self.pods_loaded = False     # False until the first podcast list answer
        self.episodes   = []
        self.queue_items = []
        self.files_items = []
        self.queue_mode  = "in_progress"   # in_progress | new | starred | up_next | history
        self.current_pod = None

        # List cursors and scroll offsets per view
        self.pod_cursor = self.pod_offset = 0
        self.ep_cursor  = self.ep_offset  = 0
        self.q_cursor   = self.q_offset   = 0
        self.f_cursor   = self.f_offset   = 0

        # ── Focus / Tab navigation ──
        self.focus_level          = self.FOCUS_CONTENT
        self.tab_cursor           = 0
        self.discover_mode_cursor = 0

        # ── Player state ──
        prefs = load_prefs()
        self.playing_pod  = None
        self.playing_ep   = None
        self.speed_idx    = prefs["speed_idx"]      # index into SPEEDS, of what is playing
        self.default_speed_idx = prefs["speed_idx"] # for podcasts without their own
        self.skip_silence = prefs["skip_silence"]   # 0=off 1=normal 2=medium 3=aggressive
        self.volume       = prefs["volume"]
        self.muted        = False
        self.boost        = bool(prefs["boost"])
        self.autoplay     = bool(prefs["autoplay"])
        self._next_up     = None     # (play generation, item) to continue with
        self.last_sync    = 0
        self.loading_stream = False  # True while a stream URL is fetched / mpv starts
        self._play_gen      = 0      # bumped per play request; stale workers give up
        self._sync_warned   = False  # a sync failure is reported once per episode
        self._quit          = False
        self.sleep_timer_end  = 0    # epoch when timer fires, 0=inactive
        self.show_sleep_menu  = False
        self.sleep_cursor     = 0
        self.sleep_chapter    = False  # pause when the current chapter ends
        self._sleep_target    = None   # position of that end
        self._sleep_pos       = 0.0
        self._paused_at       = None   # when playback was last paused
        self._synced          = None   # (uuid, position) last sent
        self.queue_confirm    = ""     # "shuffle" or "clear" waiting for a yes
        self._queue_lock      = threading.Lock()
        self._want_order      = None
        self.show_chapters    = False
        self.chapter_cursor   = 0

        # ── Overlays ──
        self.show_desc   = False
        self.desc_offset = 0
        self.show_keys   = False
        self.keys_offset = 0
        self.show_themes = False
        self.theme_cursor = 0

        # ── Search (episodes / podcasts tab) ──
        self.searching          = False
        self.search_query       = ""
        self.search_results     = []     # episode search results
        self.search_cursor      = self.search_offset     = 0
        self.pod_search_results = []     # podcast search results
        self.pod_search_cursor  = self.pod_search_offset = 0

        # ── Discover / subscribe ──
        self.discover_query     = ""
        self.discover_results   = []
        self.discover_cursor    = self.discover_offset = 0
        self.discover_searching = False
        self.subscribed_uuids   = set()
        # Curated lists: "trending" | "popular" | "featured"
        self.discover_list_mode = "trending"
        self.discover_lists     = {}   # cache: mode -> list of podcasts

        # ── Unsubscribe confirm ──
        self.unsub_confirm = False
        self.unsub_target  = None

        # ── Delete file confirm ──
        # step: 0=inactive, 1=first confirm, 2=second confirm (unplayed/in-progress)
        self.del_file_step   = 0
        self.del_file_target = None

        # ── Status bar ──
        self.status_msg   = ""
        self.status_error = False
        self.status_timer = 0

        # ── Theme setup ──
        self.THEMES        = _load_themes()
        self.current_theme = next(
            (i for i, t in enumerate(self.THEMES) if t["name"] == prefs["theme"]), 0)

        curses.start_color()
        curses.use_default_colors()
        self._truecolor = _can_redefine_colors()
        self._tc_ids    = list(range(16, 25))
        self._apply_theme(self.current_theme)

        curses.curs_set(0)
        self.scr.nodelay(True)
        self.scr.keypad(True)

    # ─────────────────────────────────────────
    # Theme
    # ─────────────────────────────────────────

    def _apply_theme(self, idx):
        t  = self.THEMES[idx]
        tc = self._truecolor

        def color(hex_val, slot):
            if hex_val.lower() in NAMED_COLORS:
                return NAMED_COLORS[hex_val.lower()]
            if tc and hex_val:
                cid = self._tc_ids[slot]
                if _hex_to_curses_color(hex_val, cid):
                    return cid
            if not hex_val:
                return curses.COLOR_WHITE
            # No palette redefinition: nearest fixed color the terminal has
            return _hex_to_256(hex_val) if curses.COLORS >= 256 else _hex_to_ansi(hex_val)

        accent = color(t["accent"],    0)
        active = color(t["green"],     1)
        info   = color(t["yellow"],    2)
        sel_fg = color(t["bright_fg"], 3)
        error  = color(t["red"],       5)
        sub    = color(t["fg"],        6)
        sel_bg = color(t["fg"],        7)
        # "default" text means the theme follows the terminal, light or dark
        normal = -1 if t["fg"] == "default" else curses.COLOR_WHITE

        curses.init_pair(1, accent,             -1)        # accent / title
        curses.init_pair(2, active,             -1)        # active / playing
        curses.init_pair(3, info,               -1)        # secondary / muted
        curses.init_pair(4, normal,             -1)        # normal text
        curses.init_pair(5, sel_fg,             sel_bg)    # selection highlight
        curses.init_pair(6, accent,             -1)        # header bar
        curses.init_pair(7, error,              -1)        # error / danger
        curses.init_pair(8, sub,                -1)        # subtitle / dim

    # ─────────────────────────────────────────
    # Data loading
    # ─────────────────────────────────────────

    def load_podcasts(self):
        self.status("Loading podcasts...")
        def _load():
            try:
                pods = self.api.subscribed_podcasts()
                pods.sort(key=lambda p: p.get("title", "").lower())
                self.podcasts         = pods
                self.subscribed_uuids = {p.get("uuid", "") for p in pods}
                self.pods_loaded      = True
                self.status("")
            except Exception as e:
                self.pods_loaded = True
                self.status(f"Error: {e}", error=True)
        threading.Thread(target=_load, daemon=True).start()

    def load_episodes(self, podcast):
        self.current_pod = podcast
        self.view        = self.VIEW_EPISODES
        self.episodes    = []
        self.ep_cursor   = self.ep_offset = 0
        self.status(f"Loading {podcast.get('title', '')}...")

        # Generation counter prevents stale results from overwriting newer ones
        self._load_gen = getattr(self, "_load_gen", 0) + 1
        gen = self._load_gen

        def _load():
            try:
                feed_url = podcast.get("url") or podcast.get("feedUrl") or None
                if gen != self._load_gen:
                    return
                eps = self.api.podcast_episodes(
                    podcast["uuid"], podcast.get("title", ""), feed_url=feed_url
                )
                if gen != self._load_gen:
                    return
                self.episodes = eps
                self.ep_cursor = self.ep_offset = 0
                if not self.episodes:
                    self.status("No episodes found. Feed may not be publicly available.", error=True)
                else:
                    self.status(f"Loaded {len(self.episodes)} episodes")
            except Exception as e:
                if gen == self._load_gen:
                    self.status(f"Error loading episodes: {e}", error=True)
        threading.Thread(target=_load, daemon=True).start()

    def _up_next_items(self):
        """Up Next in order, ready to list and to play."""
        items  = self.api.up_next_list()
        titles = {p.get("uuid"): p.get("title", "") for p in self.podcasts}
        # Up Next mixes episodes and uploaded files. A file must be
        # played through the Files API, so tell them apart here.
        try:
            files = {f.get("uuid"): f for f in self.api.files()}
        except Exception:
            files = {f.get("uuid"): f for f in self.files_items}
        for ep in items:
            ep.setdefault("podcastUuid", ep.get("podcast", ""))
            if ep.get("uuid") in files or ep.get("podcast") == FILE_PODCAST_UUID:
                ep["file"]         = files.get(ep.get("uuid")) or {
                    "uuid": ep.get("uuid"), "title": ep.get("title", "")}
                ep["podcastTitle"] = "Files"
                for k in ("playedUpTo", "playingStatus"):
                    if k in ep["file"]:
                        ep.setdefault(k, ep["file"][k])
                # The Up Next entry can carry a wrong length for
                # a file; the Files list has the real one
                if int(ep["file"].get("duration") or 0) > 0:
                    ep["duration"] = ep["file"]["duration"]
            else:
                ep.setdefault("podcastTitle", titles.get(ep.get("podcast"), ""))
        return items

    def load_queue(self, keep_cursor=False):
        self.status("Loading...")
        mode = self.queue_mode
        def _load():
            try:
                if mode == "in_progress":
                    items = self.api.in_progress()
                elif mode == "new":
                    items = self.api.new_releases()
                elif mode == "up_next":
                    items = self._up_next_items()
                elif mode == "history":
                    items  = self.api.history()
                    titles = {p.get("uuid"): p.get("title", "") for p in self.podcasts}
                    for ep in items:
                        ep.setdefault("podcastUuid", ep.get("podcast", ""))
                        ep.setdefault("podcastTitle", titles.get(ep.get("podcast"), ""))
                else:
                    items = self.api.starred()
                    for ep in items:
                        ep["starred"] = True
                if mode != self.queue_mode:
                    return  # the user switched tabs while this was loading
                self.queue_items = items
                if keep_cursor:
                    self.q_cursor = min(self.q_cursor, max(0, len(items) - 1))
                    self.q_offset = min(self.q_offset, self.q_cursor)
                else:
                    self.q_cursor = self.q_offset = 0
                self.status("")
            except Exception as e:
                self.status(f"Error: {e}", error=True)
        threading.Thread(target=_load, daemon=True).start()

    def load_files(self):
        self.status("Loading files...")
        def _load():
            try:
                files = self.api.files()
                files.sort(key=lambda f: [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', f.get('title', ''))])
                self.files_items = files
                self.f_cursor = self.f_offset = 0
                self.status("")
                try:
                    used, total = self.api.files_usage()
                    if total:
                        self.status(f"{len(files)} files · {fmt_size(used)} of {fmt_size(total)} used")
                except Exception:
                    pass
            except Exception as e:
                self.status(f"Error: {e}", error=True)
        threading.Thread(target=_load, daemon=True).start()

    def load_discover_list(self, mode=None):
        if mode:
            self.discover_list_mode = mode
        m = self.discover_list_mode
        # Use cache if available and not searching
        if m in self.discover_lists and not self.discover_query:
            self.discover_results  = self.discover_lists[m]
            self.discover_cursor   = self.discover_offset = 0
            return
        self.status(f"Loading {m}...")
        def _load():
            try:
                pods = self.api.curated_list(m)
                self.discover_lists[m] = pods
                # Only apply if still in same mode and not searching
                if self.discover_list_mode == m and not self.discover_query:
                    self.discover_results = pods
                    self.discover_cursor  = self.discover_offset = 0
                self.status("")
            except Exception as e:
                self.status(f"Error loading {m}: {e}", error=True)
        threading.Thread(target=_load, daemon=True).start()

    # ─────────────────────────────────────────
    # Player
    # ─────────────────────────────────────────

    def _stop_current(self):
        """Sync position and stop mpv if something is playing."""
        self._play_gen += 1          # cancels a play request still in flight
        self.loading_stream = False
        if self.mpv.is_running() and self.playing_pod and self.playing_ep:
            pos = self.mpv.get_position()
            self._remember_position(pos)
            self._push_sync(pos)
        self.mpv.quit()

    def _remember_position(self, pos):
        """Keep the local copy of the episode in step with what was played, so
        the lists and a later resume do not wait for the next refresh."""
        if self.playing_ep and pos and pos >= 1:
            if int(pos) != int(self.playing_ep.get("playedUpTo") or 0):
                self.playing_ep["playedUpToModified"] = str(int(time.time() * 1000))
            self.playing_ep["playedUpTo"] = int(pos)
            if int(self.playing_ep.get("playingStatus") or 0) != 3:
                self.playing_ep["playingStatus"] = 2

    def _push_sync(self, pos, status=2, wait=False):
        """Push position to the API for the current file or episode.
        status 3 marks it as played. wait=True blocks briefly (used on exit)."""
        pod = self.playing_pod
        ep  = self.playing_ep
        if not pod or not ep or not pod.get("uuid"):
            return
        if ep.get("unresolved"):
            return  # Pocket Casts has no id for this episode: nothing to sync to
        if status == 2 and (not pos or pos < 1):
            return  # never overwrite real progress with a position of zero

        # Sending a position again would overwrite what another device has
        # played since (paused here, listening on the phone)
        mark = (ep.get("uuid"), int(pos or 0))
        if status == 2 and mark == self._synced:
            return
        self._synced = mark

        def _sync():
            if pod["uuid"] == "__files__":
                err = self.api.sync_file(ep["uuid"], pos, status)
            elif status == 3:
                err = self.api.mark_played(pod["uuid"], ep["uuid"])
            else:
                err = self.api.sync_episode(pod["uuid"], ep["uuid"], pos)
            if not err:
                self._sync_warned = False
                return
            self._synced = None          # not delivered: send it again
            if not self._sync_warned:
                self._sync_warned = True
                self.status(f"Sync failed: {err}", error=True)

        t = threading.Thread(target=_sync, daemon=True)
        t.start()
        if wait:
            t.join(timeout=5)

    def _begin_playback(self, pod, ep, get_url, missing_msg):
        """Stop what is playing and start ep. Fetching the stream URL and
        starting mpv happen in a worker so the UI never freezes."""
        self._stop_current()
        self.playing_pod    = pod
        self.playing_ep     = ep
        self.speed_idx      = load_speed(speed_key(pod, ep), self.default_speed_idx)
        self._synced = self._paused_at = self._sleep_target = None
        self._sync_warned   = False
        self.loading_stream = True
        self.last_sync      = time.time()   # first periodic sync is 30s from now
        gen   = self._play_gen
        title = ep.get("title", "")
        self.status("Fetching stream...")

        def _run():
            try:
                url = get_url()
            except Exception:
                url = None
            if gen != self._play_gen:
                return
            if not url:
                self.loading_stream = False
                self.status(missing_msg, error=True)
                return

            saved_at = _millis(ep.get("playedUpToModified"))
            start = resume_start(
                ep.get("playedUpTo") or ep.get("played_up_to"),
                int(ep.get("playingStatus") or 0),
                time.time() - saved_at / 1000 if saved_at else 0,
            )
            ok = self.mpv.launch(url, speed=SPEEDS[self.speed_idx], start_pos=start,
                                 skip_silence=self.skip_silence, title=title,
                                 volume=self.volume, mute=self.muted, boost=self.boost)
            if gen != self._play_gen:
                return
            self.loading_stream = False
            if not ok:
                self.status("Could not start mpv (is it installed?)", error=True)
                return

            self.last_sync = time.time()
            if pod.get("uuid") != "__files__":
                threading.Thread(target=self._load_chapters, daemon=True,
                                 args=(pod.get("uuid"), ep, self.mpv._gen)).start()
            if ep.get("unresolved"):
                self.status("Playing. Pocket Casts does not list this episode: progress will not sync")
            else:
                self.status(f"Playing: {title[:50]}")
            self._announce_playing(pod, ep, url, gen)

        threading.Thread(target=_run, daemon=True).start()

    def _load_chapters(self, podcast_uuid, ep, mpv_gen):
        chapters = self.api.episode_chapters(podcast_uuid, ep)
        if chapters:
            self.mpv.add_chapters(chapters, mpv_gen)

    def _announce_playing(self, pod, ep, url, gen):
        """Make the episode the current item of Up Next, which is what other
        devices show as "now playing". Runs in the playback worker thread."""
        if pod.get("uuid") == "__files__":
            payload = self.api.up_next_file(ep)
            err = self.api.up_next_add("now", payload) if payload else None
            if gen == self._play_gen:
                if err:
                    self.status(f"Up Next failed: {err}", error=True)
                elif payload and self._ctx() == "upnext":
                    self.load_queue(keep_cursor=True)
            return
        payload = self.api.up_next_episode(pod.get("uuid"), ep, url)
        if not payload:
            if not ep.get("unresolved"):
                # Say why, so a list that lacks a field does not fail silently
                have = {"uuid": ep.get("uuid"), "podcast": pod.get("uuid"), "title": ep.get("title"),
                        "url": ep.get("url") or ep.get("streamUrl") or url,
                        "published": ep.get("published") or ep.get("publishedAt")}
                missing = ", ".join(k for k, v in have.items() if not v) or "a valid id"
                self.status(f"Playing. Not sent to Up Next: no {missing}")
            return
        err  = self.api.up_next_add("now", payload)
        herr = self.api.history_add(payload)
        if gen != self._play_gen:
            return
        if err:
            self.status(f"Up Next failed: {err}", error=True)
        elif herr:
            self.status(f"History not updated: {herr}", error=True)
        elif self._ctx() == "upnext":
            self.load_queue(keep_cursor=True)

    def play(self, podcast_dict, episode_dict):
        def _url():
            url = None
            if not episode_dict.get("unresolved"):
                url = self.api.episode_stream_url(podcast_dict["uuid"], episode_dict["uuid"])
            return url or episode_dict.get("url") or episode_dict.get("streamUrl")
        self._begin_playback(podcast_dict, episode_dict, _url, "Could not get episode URL")

    def play_file(self, file_dict):
        def _url():
            # The list may be old: the phone can have moved on since
            self._refresh_file(file_dict)
            return self.api.file_stream_url(file_dict["uuid"])
        self._begin_playback({"uuid": "__files__", "title": "Files"}, file_dict,
                             _url, "Could not get file URL")

    def sync_position(self):
        """Periodic sync every 30s while playing."""
        if not self.mpv.is_running() or not self.playing_pod or not self.playing_ep:
            return
        now = time.time()
        if now - self.last_sync >= 30 and not self.mpv.get_paused():
            self.last_sync = now
            pos = self.mpv.get_position()
            self._remember_position(pos)
            self._push_sync(pos)

    def _chapter_end(self, pos):
        """Where the chapter at pos ends, or None without chapters."""
        chapters = self.mpv.get_chapter_list()
        if not chapters:
            return None
        later = [c.get("time", 0) for c in chapters if c.get("time", 0) > pos + 0.5]
        return min(later) if later else (self.mpv.get_duration() or None)

    def _check_chapter_sleep(self):
        if not self.sleep_chapter or not self.mpv.is_running() or self.mpv.get_paused():
            return
        pos, speed = self.mpv.get_position(), SPEEDS[self.speed_idx]
        # A jump (seek, chapter list) moves the chapter we are waiting on
        if self._sleep_target is None or not -1 <= pos - self._sleep_pos <= 3 * speed:
            self._sleep_target = self._chapter_end(pos)
        self._sleep_pos = pos
        if self._sleep_target and pos >= self._sleep_target - 0.3 * speed:
            self.sleep_chapter, self._sleep_target = False, None
            self.mpv.pause()
            self.status("Sleep timer: paused at the end of the chapter.")

    def check_sleep_timer(self):
        """Pause playback when sleep timer expires."""
        self._check_chapter_sleep()
        if not self.sleep_timer_end or not self.mpv.is_running():
            return
        if time.time() >= self.sleep_timer_end:
            self.sleep_timer_end = 0
            pos = self.mpv.get_position()
            self._remember_position(pos)
            self._push_sync(pos)
            self.mpv.pause()
            self.status("Sleep timer: paused.")

    def check_finished(self):
        """React to mpv ending by itself.

        mpv exits with 0 when the file played to its end. Only then, and only
        near the end of the episode, is it marked as played. Any other exit
        (bad URL, network error, crash) keeps the position instead, so a
        failed stream never shows up as "played" in Pocket Casts."""
        if self.loading_stream or not self.mpv.has_exited():
            return
        pos  = self.mpv.get_position()
        dur  = self.mpv.get_duration()
        code = self.mpv.reap()
        reason = self.mpv.end_reason
        pod, ep = self.playing_pod, self.playing_ep
        if not pod or not ep:
            return
        if not dur:
            dur = float(ep.get("duration") or 0)

        # With skip silence the reported position runs behind the real one,
        # so there the clean exit code alone decides.
        # A stop or quit from outside (MPRIS) also exits with 0: mpv's own
        # end-file reason tells it apart.
        ended = (code == 0 and reason in (None, "eof")
                 and (is_finished(pos, dur) or self.skip_silence or not dur))
        title = ep.get("title", "")[:50]
        if ended:
            ep["playingStatus"] = 3
            ep["playedUpTo"]    = int(dur or pos)
            self._push_sync(dur or pos, status=3)
            self.status(f"Finished: {title}")
            if not ep.get("unresolved"):
                self._after_finish(pod.get("uuid") == "__files__", ep.get("uuid", ""))
            self.playing_ep  = None
            self.playing_pod = None
        else:
            self._remember_position(pos)
            self._push_sync(pos)
            if code == 0:
                self.status("Stopped. Press space to resume.")
            else:
                self.status(f"Playback stopped (mpv exit code {code}). Press space to resume.", error=True)

    # ─────────────────────────────────────────
    # Up Next: continue after an episode ends
    # ─────────────────────────────────────────

    def _pick_next(self, is_file, uuid, items):
        """What follows an item. A book is followed by the next of its series,
        or by the next file in Up Next, never by a podcast."""
        index = next((i for i, it in enumerate(items) if it.get("uuid") == uuid), None)
        if is_file:
            try:
                book = next_in_series(self.api.files(), uuid)
            except Exception:
                book = next_in_series(self.files_items, uuid)
            if book:
                return index, {"uuid": book.get("uuid"), "title": book.get("title", ""),
                               "file": book}
            rest = [] if index is None else [it for it in items[index + 1:] if it.get("file")]
        else:
            rest = items if index is None else items[index + 1:]
        return index, next((it for it in rest if not is_played(it)), None)

    def _after_finish(self, is_file, uuid):
        """Take the finished item out of Up Next and, with autoplay on, pick
        what follows it. The main loop starts it (see _continue_up_next)."""
        gen = self._play_gen
        # A chapter sleep timer that ran into the end of the file stops here
        sleeping, self.sleep_chapter = self.sleep_chapter, False

        def _run():
            try:
                items = self._up_next_items()
            except Exception as e:
                items = []
                if self.autoplay:
                    self.status(f"Up Next failed: {self.api._err(e)}", error=True)
            index, item = self._pick_next(is_file, uuid, items)
            # Episodes leave the queue even if it could not be read
            if index is not None or not is_file:
                self.api.up_next_remove([uuid])
            if item and self.autoplay and not sleeping:
                self._next_up = (gen, item)

        threading.Thread(target=_run, daemon=True).start()

    def _continue_up_next(self):
        if not self._next_up:
            return
        (gen, item), self._next_up = self._next_up, None
        # The user may have started something else in the meantime
        if gen == self._play_gen and not self.loading_stream and not self.mpv.is_running():
            self._play_queue_item(item)

    def _play_queue_item(self, item):
        if item.get("file"):
            self.play_file(item["file"])   # an uploaded file sitting in Up Next
            return
        pod_uuid = item.get("podcastUuid") or item.get("podcast_uuid") or item.get("podcast")
        self.play({"uuid": pod_uuid, "title": item.get("podcastTitle", "")}, item)

    # ─────────────────────────────────────────
    # Subscribe / Unsubscribe actions
    # ─────────────────────────────────────────

    def _do_subscribe(self, pod):
        title    = pod.get("title", "")
        feed_url = pod.get("feedUrl", "")
        raw_uuid = pod.get("uuid", "")

        # Determine if uuid is already a real PC uuid (has dashes, not purely numeric)
        # PC uuids look like: 395bad80-26fe-0139-32ce-0acc26574db2
        # iTunes collectionIds are purely numeric: 1234567890
        is_pc_uuid = "-" in raw_uuid and not raw_uuid.isdigit()

        if raw_uuid in self.subscribed_uuids:
            self.status(f"Already subscribed to {title}")
            return

        self.status(f"Subscribing to {title}...")

        def _sub():
            try:
                if is_pc_uuid:
                    # From curated list: UUID is already the real PC uuid
                    pc_uuid = raw_uuid
                else:
                    # From iTunes search: resolve via feed URL
                    pc_uuid = self.api.resolve_podcast_uuid(feed_url) if feed_url else None
                    if not pc_uuid:
                        self.status(f"Could not resolve UUID for {title}", error=True)
                        return

                if pc_uuid in self.subscribed_uuids:
                    self.status(f"Already subscribed to {title}")
                    return

                self.api.subscribe_podcast(pc_uuid)
                self.subscribed_uuids.add(pc_uuid)
                pods = self.api.subscribed_podcasts()
                pods.sort(key=lambda p: p.get("title", "").lower())
                self.podcasts = pods
                self.status(f"Subscribed to {title}!")
            except Exception as e:
                self.status(f"Subscribe error: {e}", error=True)

        threading.Thread(target=_sub, daemon=True).start()

    def _do_unsubscribe(self):
        pod = self.unsub_target
        self.unsub_confirm = False
        self.unsub_target  = None
        if not pod:
            return
        uuid  = pod.get("uuid", "")
        title = pod.get("title", "")
        self.status(f"Unsubscribing from {title}...")
        def _unsub():
            try:
                self.api.unsubscribe_podcast(uuid)
                self.podcasts = [p for p in self.podcasts if p.get("uuid") != uuid]
                self.subscribed_uuids.discard(uuid)
                self.pod_cursor = min(self.pod_cursor, max(0, len(self.podcasts) - 1))
                self.status(f"Unsubscribed from {title}.")
            except Exception as e:
                self.status(f"Unsubscribe error: {e}", error=True)
        threading.Thread(target=_unsub, daemon=True).start()

    # ─────────────────────────────────────────
    # Search helpers
    # ─────────────────────────────────────────

    def _update_search_results(self):
        q = self.search_query.lower().strip()
        if self.view == self.VIEW_EPISODES:
            self.search_results = [
                ep for ep in self.episodes
                if q in ep.get("title", "").lower() or q in (ep.get("description") or "").lower()
            ] if q else []
            self.search_cursor = self.search_offset = 0
        elif self.view == self.VIEW_PODCASTS:
            if len(q) >= 2:
                self.status("Searching...")
                def _search():
                    self.pod_search_results = self.api.search_podcasts(self.search_query)
                    self.pod_search_cursor  = self.pod_search_offset = 0
                    self.status("")
                threading.Thread(target=_search, daemon=True).start()
            else:
                self.pod_search_results = []
                self.pod_search_cursor  = self.pod_search_offset = 0

    def _update_discover_results(self):
        q = self.discover_query.strip()
        if len(q) < 2:
            self.discover_results = []
            self.discover_cursor  = self.discover_offset = 0
            return
        self.status("Searching...")
        def _search():
            try:
                self.discover_results = self.api.search_podcasts(q)
                self.discover_cursor  = self.discover_offset = 0
                self.status(f"{len(self.discover_results)} results" if self.discover_results else "No results.")
            except Exception as e:
                self.status(f"Search error: {e}", error=True)
        threading.Thread(target=_search, daemon=True).start()

    def _load_episodes_from_feed(self, pod):
        """Load episodes for a podcast found via search (may not be subscribed)."""
        self.current_pod = pod
        self.status(f"Loading {pod.get('title', '')}...")
        def _load():
            try:
                feed_url = pod.get("feedUrl") or self.api.podcast_feed_url(pod.get("title", ""))
                eps      = self.api.podcast_episodes_from_rss(feed_url) if feed_url else []

                # A search result only carries an iTunes id. Ask Pocket Casts
                # for its own ids so progress can sync; without them the
                # episodes still play, flagged as unresolved.
                pc_uuid = self.api.resolve_podcast_uuid(feed_url) if feed_url else None
                cache   = []
                if pc_uuid:
                    try:
                        cache = self.api.podcast_cache_episodes(pc_uuid)
                    except Exception:
                        cache = []
                if cache:
                    pod["uuid"] = pc_uuid
                    self.api.attach_real_uuids(eps, cache)
                    self.api.merge_states(pc_uuid, eps)
                else:
                    for ep in eps:
                        ep["unresolved"] = True

                self.episodes  = self.api.sort_newest(eps)
                self.ep_cursor = self.ep_offset = 0
                self.view      = self.VIEW_EPISODES
                self.status(f"Loaded {len(self.episodes)} episodes")
            except Exception as e:
                self.status(f"Error: {e}", error=True)
        threading.Thread(target=_load, daemon=True).start()

    # ─────────────────────────────────────────
    # Status bar
    # ─────────────────────────────────────────

    def status(self, msg, error=False):
        self.status_msg   = msg
        self.status_error = error
        self.status_timer = time.time()

    # ─────────────────────────────────────────
    # Drawing
    # ─────────────────────────────────────────

    def draw(self):
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        if h < 8 or w < 24:
            for y, line in enumerate(("Terminal too small", "q quits")):
                self.scr.addstr(y, 0, line)
            self.scr.refresh()
            return
        self._keep_cursor_visible()

        self._draw_header(w)
        self._draw_tabs(w)
        self._draw_separator(2, w)

        player_h  = player_height(h) if (self.mpv.is_running() or self.playing_ep) else 0
        content_h = h - 3 - player_h - 1

        self._draw_content(3, content_h, w)

        if player_h:
            self._draw_separator(h - player_h - 1, w, label=self._now_playing_label())
            self._draw_player(h - player_h, w)

        self._draw_footer(h - 1, w)

        # Overlays, bottom-up: the one that owns the keys is painted last
        for ov in reversed(OVERLAYS):
            if ov.draw and ov.is_open(self):
                getattr(self, ov.draw)()

        self.scr.refresh()

    def _keep_cursor_visible(self):
        """After a resize the selected row may be off screen: scroll to it."""
        items, cur, off, vis = self._nav_list()
        c, o = getattr(self, cur), getattr(self, off)
        o = max(min(o, c, len(items) - vis), c - vis + 1, 0)
        setattr(self, off, o)

    def _now_playing_label(self):
        if not self.playing_ep:
            return ""
        paused = self.mpv.is_running() and self.mpv.get_paused()
        state  = "⏸ PAUSED" if paused else "▶ NOW PLAYING"
        return f" {state} "

    def _draw_header(self, w):
        self.scr.attron(curses.color_pair(6) | curses.A_BOLD)
        self.scr.addstr(0, 0, " " * w)
        name = f" P O C K E T C L I  v{VERSION}"
        self.scr.addstr(0, 0, name if len(name) <= w else f" pocketcli v{VERSION}")
        self.scr.attroff(curses.color_pair(6) | curses.A_BOLD)
        room = w - len(f" P O C K E T C L I  v{VERSION}") - 3
        if self.view == self.VIEW_EPISODES and self.current_pod and room >= 8:
            bc = trunc(self.current_pod.get("title", ""), min(30, room))
            self.scr.attron(curses.color_pair(6))
            try:
                self.scr.addstr(0, w - len(bc) - 2, f"{bc} ")
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(6))

    def _current_tab_idx(self):
        """Return index in TABS matching current view/queue_mode."""
        for i, (_, _, view, qmode) in enumerate(TABS):
            if view == "queue":
                if self.view == self.VIEW_QUEUE and self.queue_mode == qmode:
                    return i
            elif view == "podcasts":
                if self.view in (self.VIEW_PODCASTS, self.VIEW_EPISODES):
                    return i
            elif view == self.view:
                return i
        return 0

    def _activate_tab(self, idx):
        """Switch to the tab at index idx."""
        _, _, view, qmode    = TABS[idx]
        self.tab_cursor      = idx
        self.focus_level     = self.FOCUS_CONTENT

        if view == "podcasts":
            self.view = self.VIEW_PODCASTS
            if not self.podcasts:
                self.load_podcasts()
        elif view == "queue":
            self.view       = self.VIEW_QUEUE
            self.queue_mode = qmode
            self.load_queue()
        elif view == "files":
            self.view = self.VIEW_FILES
            if not self.files_items:
                self.load_files()
        elif view == "discover":
            self.view             = self.VIEW_DISCOVER
            self.subscribed_uuids = {p.get("uuid", "") for p in self.podcasts}
            if not self.discover_query and not self.discover_results:
                self.load_discover_list()

    def _draw_tabs(self, w):
        """Tab bar: active=green, focused(FOCUS_TABBAR)=reverse, others=dim."""
        active_idx = self._current_tab_idx()
        full_w  = 1 + sum(len(f"[{k}] {lbl}") + 2 for k, lbl, _, _ in TABS)
        compact = full_w > w   # narrow terminal: only the active tab keeps its name
        compact_w = 1 + sum(len(f"[{k}]") + 2 for k, _, _, _ in TABS) + len(TABS[active_idx][1]) + 1
        tiny, gap = compact_w > w, 2
        if tiny:
            gap = 1
        x = 1
        for i, (key, label, _, _) in enumerate(TABS):
            is_active  = i == active_idx
            is_focused = (self.focus_level == self.FOCUS_TABBAR and i == self.tab_cursor)
            tag = f"[{key}] {label}" if (not compact or is_active or is_focused) else f"[{key}]"
            if tiny and not (is_active or is_focused):
                tag = key

            if is_focused:
                self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
            elif is_active:
                self.scr.attron(curses.color_pair(2) | curses.A_BOLD)
            else:
                self.scr.attron(curses.color_pair(3))

            try:
                self.scr.addstr(1, x, tag)
            except Exception:
                pass

            if is_focused:
                self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
            elif is_active:
                self.scr.attroff(curses.color_pair(2) | curses.A_BOLD)
            else:
                self.scr.attroff(curses.color_pair(3))

            x += len(tag) + gap

    def _do_delete_file(self):
        """Delete the target file from cloud and remove from local list."""
        f     = self.del_file_target
        self.del_file_step   = 0
        self.del_file_target = None
        if not f:
            return
        uuid  = f.get("uuid", "")
        title = f.get("title", "")
        self.status(f"Deleting {title}...")
        def _delete():
            try:
                self.api.delete_file(uuid)
                self.api.up_next_remove([uuid])
                self.files_items = [x for x in self.files_items if x.get("uuid") != uuid]
                self.f_cursor    = min(self.f_cursor, max(0, len(self.files_items) - 1))
                self.status(f"Deleted {title}.")
            except Exception as e:
                self.status(f"Delete error: {e}", error=True)
        threading.Thread(target=_delete, daemon=True).start()

    def _draw_delete_file_overlay(self):
        """Overlay for file delete confirmation (1 or 2 steps)."""
        if self.del_file_step == 0 or not self.del_file_target:
            return
        h, w  = self.scr.getmaxyx()
        f     = self.del_file_target
        title = f.get("title", "this file")
        dur   = int(f.get("duration", 0) or 0)
        pos   = int(f.get("playedUpTo", 0) or 0)

        is_second = self.del_file_step == 2

        if is_second:
            warn  = "Not finished! Delete from cloud anyway?"
            msg   = trunc(title, 44)
            ow    = max(len(warn) + 8, len(msg) + 8, 56)
            oh    = 7
        else:
            msg   = f"Delete from cloud: {trunc(title, 36)}?"
            ow    = max(len(msg) + 8, 52)
            oh    = 5

        ow = min(ow, w)
        ox = (w - ow) // 2
        oy = max(0, (h - oh) // 2)

        self._overlay_box(oy, ox, oh, ow, title="Delete File?", danger=True)

        try:
            if is_second:
                self.scr.attron(curses.color_pair(7) | curses.A_BOLD)
                self.scr.addstr(oy + 1, ox + 2, trunc(warn, ow - 4))
                self.scr.attroff(curses.color_pair(7) | curses.A_BOLD)
                self.scr.addstr(oy + 2, ox + 2, trunc(msg, ow - 4))
                # Progress hint
                hint = f"Progress: {fmt_dur(pos)} / {fmt_dur(dur)}" if pos > 5 else "Never played"
                self.scr.attron(curses.color_pair(3))
                self.scr.addstr(oy + 3, ox + 2, hint)
                self.scr.attroff(curses.color_pair(3))
                brow = oy + 5
            else:
                self.scr.addstr(oy + 1, ox + 2, trunc(msg, ow - 4))
                brow = oy + 3
        except Exception:
            pass

        self._draw_badges_at(brow, ox + 2, [("y", "confirm"), ("Esc", "cancel")])

    def _draw_separator(self, y, w, label=""):
        line = "─" * w
        if label:
            mid  = (w - len(label)) // 2
            line = "─" * mid + label + "─" * (w - mid - len(label))
        self.scr.attron(curses.color_pair(3))
        try:
            self.scr.addstr(y, 0, trunc(line, w))
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(3))

    def _draw_content(self, top, height, w):
        if self.view == self.VIEW_PODCASTS:
            self._draw_list(top, height, w, self.podcasts, self.pod_cursor, self.pod_offset,
                            lambda _, p: (p.get("title", ""), ""))

        elif self.view == self.VIEW_EPISODES:
            self._draw_list(top, height, w, self.episodes, self.ep_cursor, self.ep_offset,
                            lambda _, ep: (
                                self._ep_indicator(ep) + " " + self._star(ep) + ep.get("title", ""),
                                self._ep_right(ep),
                            ))

        elif self.view == self.VIEW_QUEUE:
            self._draw_list(top, height, w, self.queue_items, self.q_cursor, self.q_offset,
                            lambda idx, ep: (
                                self._queue_left(idx, ep, w),
                                self._queue_right(ep),
                            ))

        elif self.view == self.VIEW_FILES:
            self._draw_list(top, height, w, self.files_items, self.f_cursor, self.f_offset,
                            lambda _, f: (
                                self._file_indicator(f) + " " + f.get("title", ""),
                                self._file_right(f),
                            ))

        elif self.view == self.VIEW_DISCOVER:
            self._draw_discover(top, height, w)

    def _draw_list(self, top, height, w, items, cursor, offset, fmt):
        if not items:
            loading = "Loading" in self.status_msg or (
                self.view == self.VIEW_PODCASTS and not self.pods_loaded)
            msg = "Loading..." if loading else "No results."
            self.scr.attron(curses.color_pair(3))
            self.scr.addstr(top + 1, 2, msg)
            self.scr.attroff(curses.color_pair(3))
            return

        for i, item in enumerate(items[offset: offset + height]):
            y   = top + i
            idx = offset + i
            sel = idx == cursor

            left, right = fmt(idx, item)
            right   = fit_columns(right, w - 3 - max(18, w // 2),
                                  drop_first=self.view == self.VIEW_QUEUE)
            right_w = text_width(right)
            left_w  = w - right_w - 3
            left    = trunc(left, left_w)
            line    = f" {pad(left, left_w)} {right} "

            try:
                if sel:
                    self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                    self.scr.addstr(y, 0, trunc(line, w))
                    self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                else:
                    # Left text: use theme fg (pair 8)
                    self.scr.attron(curses.color_pair(8))
                    self.scr.addstr(y, 0, f" {pad(left, left_w)} ")
                    self.scr.attroff(curses.color_pair(8))
                    # Right text: use theme info/yellow (pair 3) - dates, durations
                    if right:
                        self.scr.attron(curses.color_pair(3))
                        try:
                            self.scr.addstr(y, 1 + left_w + 1, f"{right} ")
                        except Exception:
                            pass
                        self.scr.attroff(curses.color_pair(3))
                    # Indicator override for episodes/files
                    if self.view in (self.VIEW_EPISODES, self.VIEW_FILES):
                        stat = item.get("playingStatus", 0) or 0
                        pos  = item.get("playedUpTo", 0) or 0
                        dur  = int(item.get("duration", 0) or 0)
                        if is_played(item):
                            col = curses.color_pair(2)
                        elif pos and int(pos) > 5:
                            col = curses.color_pair(3)
                        else:
                            col = curses.color_pair(8) | curses.A_DIM
                        self.scr.addstr(y, 1, left[0], col)
            except Exception:
                pass

        # Scrollbar
        if len(items) > height:
            bar_h   = max(1, height * height // len(items))
            bar_pos = int(height * offset / len(items))
            for y in range(height):
                char = "█" if bar_pos <= y < bar_pos + bar_h else "░"
                try:
                    self.scr.addstr(top + y, w - 1, char, curses.color_pair(3))
                except Exception:
                    pass

    @staticmethod
    def _star(ep):
        return "★ " if ep.get("starred") else ""

    def _queue_left(self, idx, ep, w):
        title = self._star(ep) + ep.get("title", "")
        if self.queue_mode == "up_next":
            return ("▶ " if idx == 0 else f"{idx}. ") + title
        return title

    def _queue_right(self, ep):
        pod = ep.get("podcastTitle", "")
        if ep.get("duration"):
            return (f"{trunc(pod, 14)}  "
                    f"{fmt_dur(ep.get('playedUpTo', 0))}/{fmt_dur(ep.get('duration', 0))}")
        return trunc(pod, 26)

    def _ep_indicator(self, ep):
        stat = ep.get("playingStatus", 0) or 0
        pos  = ep.get("playedUpTo", 0) or 0
        if stat == 3:          return "●"
        elif pos and int(pos) > 5: return "◐"
        return "○"

    def _file_indicator(self, f):
        dur  = int(f.get("duration", 0) or 0)
        pos  = int(f.get("playedUpTo", 0) or 0)
        stat = int(f.get("playingStatus", 0) or 0)
        if is_played(f):                           return "●"
        elif pos > 5:                               return "◐"
        return "○"

    def _ep_right(self, ep):
        pos  = ep.get("playedUpTo", 0) or 0
        dur  = ep.get("duration", 0) or 0
        date = fmt_date(ep.get("publishedAt", ""))
        base = f"{fmt_dur(dur)}  {date}"
        return f"{fmt_dur(pos)}/{base}" if pos and int(pos) > 5 else base

    def _file_right(self, f):
        pos  = int(f.get("playedUpTo", 0) or 0)
        dur  = int(f.get("duration", 0) or 0)
        date = fmt_date(f.get("published", f.get("modifiedAt", "")))
        base = f"{fmt_dur(dur)}  {date}"
        return f"{fmt_dur(pos)}/{base}" if pos > 5 else base

    # ── Discover view ──

    def _draw_discover(self, top, height, w):
        list_top = top + 2
        list_h   = height - 2

        if self.discover_searching:
            # Show search input
            query_str = self.discover_query + "█"
            self.scr.attron(curses.color_pair(1) | curses.A_BOLD)
            try:
                self.scr.addstr(top, 2, "Search:")
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(1) | curses.A_BOLD)
            self.scr.attron(curses.color_pair(2))
            try:
                self.scr.addstr(top, 10, trunc(f"> {query_str}", w - 14))
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(2))
        else:
            # Sub-mode bar: Trending / Popular / Featured
            x = 2
            for i, (mode, label) in enumerate(DISCOVER_MODES):
                is_active  = mode == self.discover_list_mode
                is_focused = (self.focus_level == self.FOCUS_SUBMENU
                              and i == self.discover_mode_cursor)

                if is_focused:
                    self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                elif is_active:
                    self.scr.attron(curses.color_pair(2) | curses.A_BOLD)
                else:
                    self.scr.attron(curses.color_pair(3))

                try:
                    self.scr.addstr(top, x, label)
                except Exception:
                    pass

                if is_focused:
                    self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                elif is_active:
                    self.scr.attroff(curses.color_pair(2) | curses.A_BOLD)
                else:
                    self.scr.attroff(curses.color_pair(3))

                x += len(label) + 3

            self.scr.attron(curses.color_pair(3))
            try:
                hint = "Tab=nav  / search"
                self.scr.addstr(top, w - len(hint) - 2, hint)
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(3))

        self._draw_separator(top + 1, w)

        if not self.discover_results:
            hint = "No results." if self.discover_query else "Loading..."
            self.scr.attron(curses.color_pair(3))
            try:
                self.scr.addstr(list_top + 1, 2, hint)
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(3))
            return

        for i, pod in enumerate(self.discover_results[self.discover_offset: self.discover_offset + list_h]):
            idx       = self.discover_offset + i
            sel       = idx == self.discover_cursor
            already   = pod.get("uuid", "") in self.subscribed_uuids
            indicator = "✓" if already else "+"
            col_ind   = curses.color_pair(2) if already else curses.color_pair(1)
            author    = trunc(pod.get("author", ""), 18) if w >= 50 else ""
            room      = w - 26 if author else w - 6
            title     = trunc(pod.get("title", ""), room)
            line      = f"  {indicator} {pad(title, room)} {author}"
            try:
                if sel:
                    self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                    self.scr.addstr(list_top + i, 0, trunc(line, w))
                    self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                else:
                    # Title in theme fg
                    self.scr.attron(curses.color_pair(8))
                    self.scr.addstr(list_top + i, 0, trunc(line, w))
                    self.scr.attroff(curses.color_pair(8))
                    # Author in info color
                    self.scr.attron(curses.color_pair(3))
                    try:
                        self.scr.addstr(list_top + i, w - text_width(author) - 1, author)
                    except Exception:
                        pass
                    self.scr.attroff(curses.color_pair(3))
                    # Indicator in semantic color
                    self.scr.attron(col_ind | curses.A_BOLD)
                    self.scr.addstr(list_top + i, 2, indicator)
                    self.scr.attroff(col_ind | curses.A_BOLD)
            except Exception:
                pass

        if len(self.discover_results) > list_h:
            bar_h   = max(1, list_h * list_h // len(self.discover_results))
            bar_pos = int(list_h * self.discover_offset / len(self.discover_results))
            for y in range(list_h):
                char = "█" if bar_pos <= y < bar_pos + bar_h else "░"
                try:
                    self.scr.addstr(list_top + y, w - 1, char, curses.color_pair(3))
                except Exception:
                    pass

    # ── Player panel ──

    def _draw_player(self, top, w):
        pos  = self.mpv.get_position() if self.mpv.is_running() else 0
        dur  = self.mpv.get_duration() if self.mpv.is_running() else 0
        paus = self.mpv.get_paused()   if self.mpv.is_running() else True
        spd  = SPEEDS[self.speed_idx]
        if not self.mpv.is_running() and self.playing_ep:
            # Waiting to resume: the saved position, so the percentage is real
            pos = int(self.playing_ep.get("playedUpTo", 0) or 0)
            dur = int(self.playing_ep.get("duration", 0) or 0)
            if pos > dur:
                dur = 0   # a duration shorter than the position is wrong

        ep_title  = self.playing_ep.get("title", "")  if self.playing_ep  else ""
        pod_title = self.playing_pod.get("title", "") if self.playing_pod else ""

        # Chapter info (refreshed about once a second by MPV.poll)
        chapter_name = ""
        if self.mpv.is_running():
            ch_idx  = self.mpv.get_chapter()
            ch_list = self.mpv.get_chapter_list()
            if ch_list and 0 <= ch_idx < len(ch_list):
                chapter_name = ch_list[ch_idx].get("title", "")

        # Line 1: podcast / episode titles (chapter overrides if available)
        if chapter_name:
            self.scr.attron(curses.color_pair(8))
            try:
                self.scr.addstr(top, 1, trunc(f"  § {chapter_name}", w - 2))
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(8))
        else:
            self.scr.attron(curses.color_pair(1))
            self.scr.addstr(top, 1, trunc(f"♫  {pod_title}", w // 2))
            self.scr.attroff(curses.color_pair(1))
            self.scr.attron(curses.color_pair(4))
            try:
                self.scr.addstr(top, w // 2, trunc(ep_title, w - w // 2 - 1))
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(4))

        # Line 2: progress bar or paused indicator
        times   = f" {fmt_dur(pos)} / {fmt_dur(dur)} "
        spd_str = f" {spd}x"
        if not self.mpv.is_running() and self.playing_ep:
            saved = int(self.playing_ep.get("playedUpTo", 0) or 0)
            self.scr.attron(curses.color_pair(2) | curses.A_BOLD)
            try:
                line2 = f" ▶ {fmt_dur(saved)} / {fmt_dur(dur)}"
                self.scr.addstr(top + 1, 0, line2)
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(2) | curses.A_BOLD)
            self.scr.attron(curses.color_pair(3))
            try:
                hint = "  loading..." if self.loading_stream else "  press space to continue"
                self.scr.addstr(top + 1, max(18, len(line2) + 1), hint)
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(3))
        else:
            state = "⏸" if paus else "▶"
            bar_w  = max(0, w - len(times) - len(spd_str) - 5)
            filled = int(bar_w * pos / dur) if dur else 0
            bar    = "━" * filled + "─" * max(0, bar_w - filled)

            self.scr.attron(curses.color_pair(2) | curses.A_BOLD)
            self.scr.addstr(top + 1, 0, f" {state} {times}")
            self.scr.attroff(curses.color_pair(2) | curses.A_BOLD)
            self.scr.attron(curses.color_pair(3))
            try:
                if bar_w >= 8:
                    self.scr.addstr(top + 1, 4 + len(times), f"[{bar}]")
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(3))
            self.scr.attron(curses.color_pair(2))
            try:
                after = 4 + len(times) + (len(bar) + 2 if bar_w >= 8 else 0)
                self.scr.addstr(top + 1, after, spd_str)
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(2))

        # Line 3: progress, then as much detail as the width allows
        pct      = int(pos / dur * 100) if dur else 0
        sleep    = ""
        if self.sleep_timer_end:
            tm, ts = divmod(max(0, int(self.sleep_timer_end - time.time())), 60)
            sleep  = f"Sleep {tm}:{ts:02d}"
        elif self.sleep_chapter:
            sleep  = "Sleep: end of chapter"
        parts = [f"{pct}%", sleep]
        if self.mpv.is_running() and dur:
            parts.append(f"total -{fmt_dur(max(1, (dur - pos) / spd))}")
            end = self._chapter_end(pos)
            if end:
                parts.append(f"chapter -{fmt_dur(max(1, (end - pos) / spd))}")
        if self.skip_silence:
            parts.append("skip:" + ["", "normal", "medium", "aggressive"][self.skip_silence])
        if self.muted:
            parts.append("muted")
        elif self.volume != 100:
            parts.append(f"vol:{self.volume}%")
        if self.boost:
            parts.append("boost")
        if not self.autoplay:
            parts.append("autoplay:off")
        line3 = ""
        for part in filter(None, parts):
            if text_width(line3) + text_width(part) + 2 <= w - 1:
                line3 += f"  {part}" if line3 else f" {part}"
        self.scr.attron(curses.color_pair(3))
        self.scr.addstr(top + 2, 0, line3)
        # No room for a key bar on a short terminal: still say where the keys are
        if player_height(self.scr.getmaxyx()[0]) == 4 and text_width(line3) <= w - 10:
            self.scr.addstr(top + 2, w - 8, "? keys")
        self.scr.attroff(curses.color_pair(3))

        # Line 4: playback keys, when the terminal is tall enough
        if player_height(self.scr.getmaxyx()[0]) == 6:
            self._draw_badges(top + 3, w, fit_badges(
                [(row.blabel, row.pbadge) for row in KEYMAP if row.pbadge], w))

    # ── Footer ──

    def _draw_footer(self, y, w):
        msg   = self.status_msg
        color = curses.color_pair(7) if self.status_error else curses.color_pair(3)

        # Auto-clear status after 4s
        if msg and time.time() - self.status_timer > 4:
            self.status_msg   = ""
            self.status_error = False
            msg = ""

        if msg:
            try:
                self.scr.attron(color)
                self.scr.addstr(y, 0, trunc(f" {msg}", w))
                self.scr.attroff(color)
            except Exception:
                pass
            return

        # On a short terminal this row belongs to the player panel
        h = self.scr.getmaxyx()[0]
        if (self.mpv.is_running() or self.playing_ep) and player_height(h) == 4:
            return
        self._draw_badges(y, w, fit_badges(FOOTER.get(self._ctx(), []), w, FOOTER_ALWAYS))

    def _draw_badges(self, y, w, badges):
        x = 1
        for label, desc in badges:
            if x >= w - 2:
                break
            try:
                self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                self.scr.addstr(y, x, f" {label} ")
                self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                x += len(label) + 2
                self.scr.attron(curses.color_pair(3))
                self.scr.addstr(y, x, f"{desc} ")
                self.scr.attroff(curses.color_pair(3))
                x += len(desc) + 2
            except Exception:
                pass

    # ── Overlays ──

    def _overlay_box(self, oy, ox, oh, ow, title="", danger=False):
        """Draw a bordered box. Returns inner area coords."""
        pair = curses.color_pair(7) if danger else curses.color_pair(1)
        for y in range(oh):
            try:
                if y == 0 or y == oh - 1:
                    self.scr.attron(pair)
                    self.scr.addstr(oy + y, ox, "─" * ow)
                    self.scr.attroff(pair)
                else:
                    self.scr.addstr(oy + y, ox, "│" + " " * (ow - 2) + "│")
            except Exception:
                pass
        if title:
            self.scr.attron(pair | curses.A_BOLD)
            try:
                self.scr.addstr(oy, ox + 2, f"┤ {title} ├")
            except Exception:
                pass
            self.scr.attroff(pair | curses.A_BOLD)

    def _draw_search_overlay(self):
        if not self.searching:
            return
        h, w = self.scr.getmaxyx()
        ow = min(w - 4, 80)
        oh = min(h - 4, 24)
        ox = (w - ow) // 2
        oy = (h - oh) // 2

        for y in range(oh):
            try:
                self.scr.attron(curses.color_pair(4))
                self.scr.addstr(oy + y, ox, " " * ow)
                self.scr.attroff(curses.color_pair(4))
            except Exception:
                pass

        is_ep  = self.view == self.VIEW_EPISODES
        label  = "Search episodes:" if is_ep else "Search podcasts:"
        self.scr.attron(curses.color_pair(1) | curses.A_BOLD)
        try:
            self.scr.addstr(oy, ox + 2, f" {label} ")
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(1) | curses.A_BOLD)

        self.scr.attron(curses.color_pair(2))
        try:
            self.scr.addstr(oy + 1, ox + 2, trunc(f"> {self.search_query}█", ow - 4))
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(2))

        self.scr.attron(curses.color_pair(3))
        try:
            self.scr.addstr(oy + 2, ox + 2, "─" * (ow - 4))
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(3))

        items  = self.search_results if is_ep else self.pod_search_results
        cursor = self.search_cursor  if is_ep else self.pod_search_cursor
        offset = self.search_offset  if is_ep else self.pod_search_offset

        if not items:
            hint = "No results." if len(self.search_query) > 1 else "Type to search..."
            self.scr.attron(curses.color_pair(3))
            try:
                self.scr.addstr(oy + 3, ox + 2, hint)
            except Exception:
                pass
            self.scr.attroff(curses.color_pair(3))
        else:
            max_rows = oh - 5
            for i, item in enumerate(items[offset: offset + max_rows]):
                idx = offset + i
                sel = idx == cursor
                if is_ep:
                    left  = trunc(item.get("title", ""), ow - 16)
                    right = fmt_dur(item.get("duration", 0))
                else:
                    left  = trunc(item.get("title", ""), ow - 20)
                    right = trunc(item.get("author", ""), 16)
                line = f" {left:<{ow - len(right) - 5}} {right} "
                try:
                    if sel:
                        self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                        self.scr.addstr(oy + 3 + i, ox, trunc(line, ow))
                        self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                    else:
                        self.scr.addstr(oy + 3 + i, ox, trunc(line, ow))
                except Exception:
                    pass

        self.scr.attron(curses.color_pair(3))
        try:
            self.scr.addstr(oy + oh - 1, ox + 2, "Enter=select  Esc=close")
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(3))

    def _draw_badges_at(self, y, x, badges):
        """Draw badges starting at a specific x position (for overlays)."""
        for label, desc in badges:
            try:
                self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                self.scr.addstr(y, x, f" {label} ")
                self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                x += len(label) + 2
                self.scr.attron(curses.color_pair(3))
                self.scr.addstr(y, x, f"{desc} ")
                self.scr.attroff(curses.color_pair(3))
                x += len(desc) + 2
            except Exception:
                pass

    def _draw_desc_overlay(self):
        if not self.show_desc:
            return
        ep = None
        if self.view == self.VIEW_EPISODES and self.episodes:
            ep = self.episodes[self.ep_cursor]
        elif self.view == self.VIEW_QUEUE and self.queue_items:
            ep = self.queue_items[self.q_cursor]
        if not ep:
            return

        h, w = self.scr.getmaxyx()
        ow = min(w - 6 if w >= 60 else w, 76)
        oh = min(h - 6 if h >= 22 else h - 2, 22)
        ox = (w - ow) // 2
        oy = (h - oh) // 2

        self._overlay_box(oy, ox, oh, ow, title=trunc(ep.get("title", ""), ow - 6))

        desc = html_to_text(ep.get("description") or "No description available.")
        desc = re.sub(r"https?://\S+", "", desc)
        desc = re.sub(r"\s+", " ", desc).strip()

        # Split into chapters at timestamp markers
        chunk_pat  = re.compile(r"\(?\d{1,2}:\d{2}(?::\d{2})?\)?")
        parts      = chunk_pat.split(desc)
        timestamps = chunk_pat.findall(desc)
        lines      = []

        for i, part in enumerate(parts):
            part = part.strip()
            if not part:
                continue
            if i > 0 and i - 1 < len(timestamps):
                lines.append("─" * (ow - 4))
                lines.append(f"▶ {timestamps[i - 1].strip('()')}")
            for word in part.split():
                if lines and not lines[-1].startswith("─") and not lines[-1].startswith("▶"):
                    if text_width(lines[-1]) + text_width(word) + 1 <= ow - 4:
                        lines[-1] += f" {word}"
                        continue
                lines.append(word)

        if not lines:
            lines = ["No description available."]

        max_lines   = oh - 3
        desc_offset = getattr(self, "desc_offset", 0)

        for i, line in enumerate(lines[desc_offset: desc_offset + max_lines]):
            try:
                if line.startswith("─"):
                    self.scr.attron(curses.color_pair(3))
                    self.scr.addstr(oy + 1 + i, ox + 2, trunc(line, ow - 4))
                    self.scr.attroff(curses.color_pair(3))
                elif line.startswith("▶"):
                    self.scr.attron(curses.color_pair(2) | curses.A_BOLD)
                    self.scr.addstr(oy + 1 + i, ox + 2, trunc(line, ow - 4))
                    self.scr.attroff(curses.color_pair(2) | curses.A_BOLD)
                else:
                    self.scr.addstr(oy + 1 + i, ox + 2, trunc(line, ow - 4))
            except Exception:
                pass

        self.scr.attron(curses.color_pair(3))
        try:
            if len(lines) > max_lines:
                remaining  = len(lines) - desc_offset - max_lines
                scroll_hint = f"↓ {remaining} more" if remaining > 0 else "─ end ─"
                self.scr.addstr(oy + oh - 1, ox + ow - len(scroll_hint) - 4, scroll_hint)
            self.scr.addstr(oy + oh - 1, ox + 2, "┤ d / Esc = close ├")
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(3))

    def _draw_chapter_overlay(self):
        if not self.show_chapters:
            return
        chapters = self.mpv.get_chapter_list()
        h, w = self.scr.getmaxyx()
        ow = min(w - 6, 64)
        oh = min(h - 2, max(1, len(chapters)) + 2)
        ox = (w - ow) // 2
        oy = max(1, (h - oh) // 2)
        self._overlay_box(oy, ox, oh, ow, title="Chapters")
        rows  = max(1, oh - 2)
        first = max(0, min(self.chapter_cursor - rows // 2, len(chapters) - rows))
        now   = self.mpv.get_chapter()
        ends  = [c.get("time", 0) for c in chapters[1:]] + [self.mpv.get_duration()]
        for i, (ch, end) in enumerate(zip(chapters, ends)):
            if not first <= i < first + rows:
                continue
            length = fmt_dur(max(0, end - ch.get("time", 0)))
            name   = trunc(ch.get("title") or f"Chapter {i + 1}", ow - len(length) - 8)
            line   = f"{'▶' if i == now else ' '} {pad(name, ow - len(length) - 8)}  {length}"
            attr   = (curses.A_REVERSE | curses.A_BOLD if i == self.chapter_cursor
                      else curses.color_pair(2 if i == now else 4))
            try:
                self.scr.addstr(oy + 1 + i - first, ox + 2, line, attr)
            except Exception:
                pass
        try:
            self.scr.addstr(oy + oh - 1, ox + 2, "┤ Enter=jump  Esc=close ├", curses.color_pair(3))
        except Exception:
            pass

    def _draw_theme_overlay(self):
        if not self.show_themes:
            return
        h, w = self.scr.getmaxyx()
        ow = min(w if w < 46 else w - 6, 40)
        oh = min(h - 2, len(self.THEMES) + 4)
        ox = (w - ow) // 2
        oy = max(1, (h - oh) // 2)

        self._overlay_box(oy, ox, oh, ow, title="Theme")

        # Show a window of the list that always contains the cursor
        rows  = max(1, oh - 4)
        first = max(0, min(self.theme_cursor - rows // 2, len(self.THEMES) - rows))
        for i, theme in enumerate(self.THEMES[first: first + rows]):
            sel    = first + i == self.theme_cursor
            active = first + i == self.current_theme
            bullet = "●" if active else "○"
            try:
                if sel:
                    self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                    self.scr.addstr(oy + 1 + i, ox + 2, clip(f"  {bullet} {theme['name']:<24}", ow - 4))
                    self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                else:
                    col = curses.color_pair(2) if active else curses.color_pair(4)
                    self.scr.attron(col)
                    self.scr.addstr(oy + 1 + i, ox + 2, clip(f"  {bullet} {theme['name']:<24}", ow - 4))
                    self.scr.attroff(col)
            except Exception:
                pass

        self.scr.attron(curses.color_pair(3))
        try:
            self.scr.addstr(oy + oh - 1, ox + 2, "┤ Enter=apply  Esc=close ├")
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(3))

    def _draw_keymap_overlay(self):
        if not self.show_keys:
            return
        h, w = self.scr.getmaxyx()
        two  = w >= 78
        cols = [help_lines(c) for c in HELP_COLUMNS] if two else [help_lines(SECTIONS)]
        ow   = min(w, 80 if two else 46)
        total            = max(len(c) for c in cols)
        oh               = min(h, total + 2)
        ox, oy           = (w - ow) // 2, (h - oh) // 2
        max_lines        = max(1, oh - 2)
        self.keys_offset = max(0, min(self.keys_offset, total - max_lines))

        self._overlay_box(oy, ox, oh, ow, title="Keys")
        col_w = (ow - 4) // len(cols)
        for n, lines in enumerate(cols):
            x = ox + 2 + n * col_w
            for i, (key, text) in enumerate(lines[self.keys_offset: self.keys_offset + max_lines]):
                if text is None:
                    self.scr.addstr(oy + 1 + i, x, key, curses.color_pair(2) | curses.A_BOLD)
                else:
                    self.scr.addstr(oy + 1 + i, x + 1, key, curses.color_pair(3))
                    self.scr.addstr(oy + 1 + i, x + 10, trunc(text, col_w - 11))

        more = total - self.keys_offset - max_lines
        hint = f" ↓ {more} more " if more > 0 else ""
        close = "┤ ↑↓ scroll · Esc close ├" if total > max_lines else "┤ Esc close ├"
        self.scr.addstr(oy + oh - 1, ox + 2, trunc(close, ow - 4 - len(hint)), curses.color_pair(3))
        if hint:
            self.scr.addstr(oy + oh - 1, ox + ow - len(hint) - 2, hint, curses.color_pair(3))

    def _sleep_options(self):
        """Return current sleep timer options list as (label, minutes)."""
        opts = [
            ("5 minutes",  5),
            ("15 minutes", 15),
            ("30 minutes", 30),
            ("60 minutes", 60),
        ]
        if self.mpv.is_running() and self.mpv.get_chapter_list():
            opts.insert(0, ("End of chapter", -2))
        if self.sleep_timer_end:
            remaining = max(0, int(self.sleep_timer_end - time.time()))
            m, s = divmod(remaining, 60)
            opts.insert(0, (f"Cancel timer ({m}:{s:02d} left)", -1))
        elif self.sleep_chapter:
            opts.insert(0, ("Cancel timer (end of chapter)", -1))
        return opts

    def _draw_sleep_menu_overlay(self):
        if not self.show_sleep_menu:
            return
        h, w    = self.scr.getmaxyx()
        options = self._sleep_options()
        ow      = min(38, w)
        oh      = min(len(options) + 4, h)
        ox      = (w - ow) // 2
        oy      = (h - oh) // 2

        self._overlay_box(oy, ox, oh, ow, title="Sleep Timer")

        rows  = max(1, oh - 2)
        first = max(0, min(self.sleep_cursor - rows // 2, len(options) - rows))
        for i, (label, _) in enumerate(options[first: first + rows]):
            sel = first + i == self.sleep_cursor
            try:
                if sel:
                    self.scr.attron(curses.A_REVERSE | curses.A_BOLD)
                    self.scr.addstr(oy + 1 + i, ox + 2, clip(f"  {label:<26}", ow - 4))
                    self.scr.attroff(curses.A_REVERSE | curses.A_BOLD)
                else:
                    self.scr.attron(curses.color_pair(3))
                    self.scr.addstr(oy + 1 + i, ox + 2, clip(f"  {label:<26}", ow - 4))
                    self.scr.attroff(curses.color_pair(3))
            except Exception:
                pass

        self.scr.attron(curses.color_pair(3))
        try:
            self.scr.addstr(oy + oh - 1, ox + 2, trunc("┤ Enter select · Esc close ├", ow - 4))
        except Exception:
            pass
        self.scr.attroff(curses.color_pair(3))

    def _draw_unsub_confirm_overlay(self):
        if not self.unsub_confirm or not self.unsub_target:
            return
        h, w  = self.scr.getmaxyx()
        title = self.unsub_target.get("title", "this podcast")
        msg   = f"Unsubscribe from: {trunc(title, 40)}?"
        ow    = min(max(len(msg) + 8, 52), w)
        oh    = 5
        ox    = (w - ow) // 2
        oy    = (h - oh) // 2

        self._overlay_box(oy, ox, oh, ow, title="Unsubscribe?", danger=True)
        try:
            self.scr.addstr(oy + 1, ox + 2, trunc(msg, ow - 4))
        except Exception:
            pass
        self._draw_badges_at(oy + 3, ox + 2, [("y", "confirm"), ("Esc", "cancel")])

    # ─────────────────────────────────────────
    # Input handling
    # ─────────────────────────────────────────

    def _top_overlay(self):
        """The open overlay that owns the keyboard, or None."""
        for ov in OVERLAYS:
            if ov.is_open(self):
                return ov
        return None

    def handle_key(self, key):
        """Route one key press. Returns False when the app should quit."""
        top = self._top_overlay()

        # ── q: close what is open, then quit (a text field types the letter) ──
        if key in (ord("q"), ord("Q")) and not (top and top.text):
            if top:
                getattr(self, top.close)()
            elif self.focus_level != self.FOCUS_CONTENT:
                self.focus_level = self.FOCUS_CONTENT
            else:
                return False
            return True

        # ── Esc: close what is open, then step back ──
        if key == 27:
            if top:
                getattr(self, top.close)()
            elif self.focus_level != self.FOCUS_CONTENT:
                self.focus_level = self.FOCUS_CONTENT
            elif self.view == self.VIEW_EPISODES:
                self.view = self.VIEW_PODCASTS
            return True

        # ── An open overlay takes every other key ──
        if top:
            getattr(self, top.key)(key)
            return True

        # ── Tab / Shift+Tab: cycle focus ──
        if key == 9:
            self._focus_next()
            return True
        if key == curses.KEY_BTAB:
            self._focus_prev()
            return True

        # ── Focus-aware navigation ──
        if self.focus_level == self.FOCUS_TABBAR:
            if key in (curses.KEY_RIGHT, ord("l")):
                self.tab_cursor = (self.tab_cursor + 1) % len(TABS)
            elif key in (curses.KEY_LEFT, ord("h")):
                self.tab_cursor = (self.tab_cursor - 1) % len(TABS)
            elif key in _ENTER:
                self._activate_tab(self.tab_cursor)
            return True

        if self.focus_level == self.FOCUS_SUBMENU and self.view == self.VIEW_DISCOVER:
            if key in (curses.KEY_RIGHT, ord("l")):
                self.discover_mode_cursor = (self.discover_mode_cursor + 1) % len(DISCOVER_MODES)
            elif key in (curses.KEY_LEFT, ord("h")):
                self.discover_mode_cursor = (self.discover_mode_cursor - 1) % len(DISCOVER_MODES)
            elif key in _ENTER:
                mode = DISCOVER_MODES[self.discover_mode_cursor][0]
                self.discover_query = ""
                self.load_discover_list(mode)
                self.focus_level = self.FOCUS_CONTENT
            return True

        # ── Everything else comes from the key registry ──
        self._dispatch(key)
        return True

    def _ctx(self):
        """The view name the key registry sees. The Up Next tab shares the
        queue view but has its own keys, so it reports as "upnext"."""
        if self.view == self.VIEW_QUEUE and self.queue_mode == "up_next":
            return "upnext"
        return self.view

    def _dispatch(self, key):
        """Run the registry action bound to key in the current view, if any."""
        ctx = self._ctx()
        for row in KEYMAP:
            if row.views is not None and ctx not in row.views:
                continue
            if row.needs == "mpv" and not self.mpv.is_running():
                continue
            for codes, action, arg in row.binds:
                if key in codes:
                    handler = getattr(self, f"_act_{action}")
                    if arg is None:
                        handler()
                    else:
                        handler(arg)
                    return True
        return False

    # ── Registry actions: lists ──

    def _nav_list(self):
        """(items, cursor attribute, offset attribute, visible rows) of the current view."""
        vis = max(1, self._visible_rows())
        if self.view == self.VIEW_PODCASTS:
            return self.podcasts, "pod_cursor", "pod_offset", vis
        if self.view == self.VIEW_EPISODES:
            return self.episodes, "ep_cursor", "ep_offset", vis
        if self.view == self.VIEW_QUEUE:
            return self.queue_items, "q_cursor", "q_offset", vis
        if self.view == self.VIEW_FILES:
            return self.files_items, "f_cursor", "f_offset", vis
        return self.discover_results, "discover_cursor", "discover_offset", max(1, vis - 2)

    def _move_cursor(self, delta):
        items, cur, off, vis = self._nav_list()
        c, o = self._scroll(getattr(self, cur), getattr(self, off), delta, len(items), vis)
        setattr(self, cur, c)
        setattr(self, off, o)

    def _selected(self):
        items, cur, _, _ = self._nav_list()
        idx = getattr(self, cur)
        return items[idx] if 0 <= idx < len(items) else None

    def _act_move(self, delta):
        self._move_cursor(delta)

    def _act_page(self, direction):
        self._move_cursor(direction * self._nav_list()[3])

    def _act_edge(self, direction):
        self._move_cursor(direction * max(1, len(self._nav_list()[0])))

    def _act_tab(self, idx):
        self._activate_tab(idx)

    def _act_select(self):
        item = self._selected()
        if item is None:
            return
        if self.view == self.VIEW_PODCASTS:
            self.load_episodes(item)
        elif self.view == self.VIEW_EPISODES:
            self.play(self.current_pod, item)
        elif self.view == self.VIEW_QUEUE:
            self._play_queue_item(item)
        elif self.view == self.VIEW_FILES:
            self.play_file(item)
        elif self.view == self.VIEW_DISCOVER:
            self._do_subscribe(item)

    def _act_back(self):
        self.view = self.VIEW_PODCASTS

    def _act_search(self):
        if self.view == self.VIEW_DISCOVER:
            self.discover_searching = True
            return
        self.searching          = True
        self.search_query       = ""
        self.search_results     = []
        self.pod_search_results = []
        self.search_cursor      = self.search_offset     = 0
        self.pod_search_cursor  = self.pod_search_offset = 0

    def _act_describe(self):
        if self._selected() is not None:
            self.show_desc   = True
            self.desc_offset = 0

    def _act_unsubscribe(self):
        pod = self._selected()
        if pod is not None:
            self.unsub_target  = pod
            self.unsub_confirm = True

    def _act_delete_file(self):
        f = self._selected()
        if f is not None:
            self.del_file_target = f
            self.del_file_step   = 1

    def _item_podcast_uuid(self, item):
        if self.view == self.VIEW_EPISODES:
            return (self.current_pod or {}).get("uuid", "")
        return item.get("podcastUuid") or item.get("podcast_uuid") or item.get("podcast") or ""

    def _act_queue_add(self, where):
        item = self._selected()
        if item is None:
            return
        if self.view == self.VIEW_FILES or item.get("file"):
            payload = self.api.up_next_file(item.get("file") or item)
        else:
            payload = self.api.up_next_episode(self._item_podcast_uuid(item), item)
        if not payload:
            self.status("Cannot add to Up Next: Pocket Casts does not list this episode", error=True)
            return
        title = item.get("title", "")[:40]
        def _add():
            err = self.api.up_next_add(where, payload)
            if err:
                self.status(f"Up Next failed: {err}", error=True)
            else:
                self.status(f"Up Next ({'next' if where == 'next' else 'last'}): {title}")
        threading.Thread(target=_add, daemon=True).start()

    def _act_queue_move(self, delta):
        """Swap the selected item with its neighbour. The first item is what
        is current, so it stays put."""
        i, j = self.q_cursor, self.q_cursor + delta
        if not (0 <= i < len(self.queue_items) and 0 <= j < len(self.queue_items)):
            return
        if 0 in (i, j):
            self.status("The current item stays first. Play another to change it")
            return
        items = list(self.queue_items)
        items[i], items[j] = items[j], items[i]
        self.queue_items = items
        self._move_cursor(delta)
        self._want_order = [e.get("uuid") for e in items]
        threading.Thread(target=self._send_order, daemon=True).start()

    def _send_order(self):
        """Send the latest order asked for; quick key presses become one call."""
        with self._queue_lock:
            order, self._want_order = self._want_order, None
            if not order:
                return
            rank = {uuid: n for n, uuid in enumerate(order)}

            def _arrange(current):
                # Anything we did not know about keeps its place at the end
                return current[:1] + sorted(current[1:],
                                            key=lambda e: rank.get(e["uuid"], len(rank)))

            err = self.api.up_next_replace(_arrange)
        if err:
            self.status(f"Up Next failed: {err}", error=True)
            if self._ctx() == "upnext":
                self.load_queue(keep_cursor=True)

    def _act_queue_confirm(self, what):
        if len(self.queue_items) > (1 if what == "clear" else 2):
            self.queue_confirm = what

    def _close_queue_confirm(self):
        self.queue_confirm = ""

    def _key_queue_confirm(self, key):
        what, self.queue_confirm = self.queue_confirm, ""
        if key not in (ord("y"), ord("Y")):
            return

        def _arrange(current):
            rest = current[1:]
            if what == "clear":
                return current[:1]
            random.shuffle(rest)
            return current[:1] + rest

        def _run():
            with self._queue_lock:
                err = self.api.up_next_replace(_arrange)
            if err:
                self.status(f"Up Next failed: {err}", error=True)
                return
            self.status("Up Next cleared" if what == "clear" else "Up Next shuffled")
            if self._ctx() == "upnext":
                self.load_queue()

        threading.Thread(target=_run, daemon=True).start()

    def _draw_queue_confirm_overlay(self):
        h, w = self.scr.getmaxyx()
        msg  = (f"Remove the {len(self.queue_items) - 1} queued items?"
                if self.queue_confirm == "clear" else "Shuffle the queued items?")
        ow, oh = max(len(msg) + 8, 46), 5
        ow = min(ow, w)
        ox, oy = (w - ow) // 2, (h - oh) // 2
        self._overlay_box(oy, ox, oh, ow, title="Up Next", danger=True)
        try:
            self.scr.addstr(oy + 1, ox + 2, trunc(msg, ow - 4))
        except Exception:
            pass
        self._draw_badges_at(oy + 3, ox + 2, [("y", "confirm"), ("Esc", "cancel")])

    def _act_queue_remove(self):
        item = self._selected()
        if item is None:
            return
        uuid, title = item.get("uuid", ""), item.get("title", "")[:40]
        def _remove():
            err = self.api.up_next_remove([uuid])
            if err:
                self.status(f"Up Next failed: {err}", error=True)
                return
            self.queue_items = [e for e in self.queue_items if e.get("uuid") != uuid]
            self.q_cursor    = min(self.q_cursor, max(0, len(self.queue_items) - 1))
            self.status(f"Removed from Up Next: {title}")
        threading.Thread(target=_remove, daemon=True).start()

    def _act_star(self):
        item = self._selected()
        if item is None:
            return
        if item.get("file") or item.get("podcast") == FILE_PODCAST_UUID:
            self.status("Uploaded files cannot be starred", error=True)
            return
        pod_uuid = self._item_podcast_uuid(item)
        new      = not item.get("starred")
        status   = int(item.get("playingStatus") or 0)
        title    = item.get("title", "")[:40]
        def _star():
            err = self.api.set_star(pod_uuid, item.get("uuid", ""), new, status)
            if err:
                self.status(f"Star failed: {err}", error=True)
                return
            item["starred"] = new
            if not new and self.view == self.VIEW_QUEUE and self.queue_mode == "starred":
                self.queue_items = [e for e in self.queue_items if e is not item]
                self.q_cursor    = min(self.q_cursor, max(0, len(self.queue_items) - 1))
            self.status(f"{'Starred' if new else 'Unstarred'}: {title}")
        threading.Thread(target=_star, daemon=True).start()

    def _act_mark_played(self):
        item = self._selected()
        if item is None:
            return
        is_file = (self.view == self.VIEW_FILES or bool(item.get("file"))
                   or item.get("podcast") == FILE_PODCAST_UUID)
        target   = item.get("file") or item
        uuid     = target.get("uuid", "")
        pod_uuid = "" if is_file else self._item_podcast_uuid(item)
        if not is_file and (item.get("unresolved") or not _UUID_RE.fullmatch(uuid or "")
                            or not _UUID_RE.fullmatch(pod_uuid or "")):
            self.status("Pocket Casts does not list this episode", error=True)
            return
        played = not is_played(item)
        length = int(target.get("duration") or item.get("duration") or 0)
        title  = item.get("title", "")[:40]

        # The player would sync its own position over the new state
        if self.playing_ep and self.playing_ep.get("uuid") == uuid:
            self._play_gen += 1
            self.loading_stream = False
            self.mpv.quit()
            self.playing_ep = self.playing_pod = None

        def _mark():
            if is_file:
                err = self.api.sync_file(uuid, length if played else 0, 3 if played else 1)
            elif played:
                err = self.api.mark_played(pod_uuid, uuid)
            else:
                err = self.api.mark_unplayed(pod_uuid, uuid)
            if err:
                self.status(f"Sync failed: {err}", error=True)
                return
            for it in [item, target] + [f for f in self.files_items if f.get("uuid") == uuid]:
                it["playingStatus"] = 3 if played else 1
                it["playedUpTo"]    = length if played else 0
            if played:
                self.api.up_next_remove([uuid])
            gone = (self.queue_mode == "in_progress"
                    or (self.queue_mode == "up_next" and played))
            if self.view == self.VIEW_QUEUE and gone:
                self.queue_items = [e for e in self.queue_items if e is not item]
                self.q_cursor    = min(self.q_cursor, max(0, len(self.queue_items) - 1))
            self.status(f"Marked as {'played' if played else 'not played'}: {title}")

        threading.Thread(target=_mark, daemon=True).start()

    def _act_reload(self):
        if self.view == self.VIEW_PODCASTS:
            self.load_podcasts()
        elif self.view == self.VIEW_QUEUE:
            self.load_queue(keep_cursor=True)
        elif self.view == self.VIEW_FILES:
            self.load_files()

    # ── Registry actions: player ──

    def _act_toggle_play(self):
        if self.loading_stream:
            return
        if self.mpv.is_running():
            self.mpv.pause_toggle()
            if self.mpv.get_paused() and self.playing_pod and self.playing_ep:
                pos = self.mpv.get_position()
                self._remember_position(pos)
                self._push_sync(pos)
                self.last_sync = time.time()
        elif self.playing_ep:
            if self.playing_pod and self.playing_pod.get("uuid") == "__files__":
                self.play_file(self.playing_ep)
            else:
                self.play(self.playing_pod or {"uuid": "", "title": ""}, self.playing_ep)

    def _act_seek(self, secs):
        self.mpv.seek(secs)

    def _act_chapter(self, direction):
        if direction > 0:
            self.mpv.next_chapter()
        else:
            self.mpv.prev_chapter()

    def _act_chapter_list(self):
        if not self.mpv.get_chapter_list():
            self.status("This one has no chapters")
            return
        self.show_chapters  = True
        self.chapter_cursor = max(0, self.mpv.get_chapter())

    def _close_chapters(self):
        self.show_chapters = False

    def _key_chapters(self, key):
        total = len(self.mpv.get_chapter_list())
        step  = {curses.KEY_DOWN: 1, ord("j"): 1, curses.KEY_UP: -1, ord("k"): -1,
                 curses.KEY_NPAGE: 10, curses.KEY_PPAGE: -10}.get(key)
        if step:
            self.chapter_cursor = max(0, min(total - 1, self.chapter_cursor + step))
        elif key in _ENTER:
            self.mpv.set_chapter(self.chapter_cursor)
            self.show_chapters = False
        elif key == ord("C"):
            self.show_chapters = False

    def _act_speed(self, direction):
        self.speed_idx = max(0, min(len(SPEEDS) - 1, self.speed_idx + direction))
        if self.mpv.is_running():
            self.mpv.set_speed(SPEEDS[self.speed_idx])
        # Remembered for this podcast or file, and the default for ones not set yet
        self.default_speed_idx = self.speed_idx
        if self.playing_pod:
            save_speed(speed_key(self.playing_pod, self.playing_ep), self.speed_idx)
        self.status(f"Speed: {SPEEDS[self.speed_idx]}x")
        self._save_prefs()

    def _act_cycle_silence(self):
        self.skip_silence = (self.skip_silence + 1) % 4
        if self.mpv.is_running():
            self.mpv.set_filters(self.skip_silence, self.boost)
        labels = ["off", "normal", "medium", "aggressive"]
        self.status(f"Skip silence: {labels[self.skip_silence]}")
        self._save_prefs()

    def _act_volume(self, direction):
        self.volume = max(0, min(VOLUME_MAX, self.volume + direction * VOLUME_STEP))
        self.muted  = False
        if self.mpv.is_running():
            self.mpv.set_mute(False)
            self.mpv.set_volume(self.volume)
        self.status(f"Volume: {self.volume}%")
        self._save_prefs()

    def _act_mute(self):
        self.muted = not self.muted
        if self.mpv.is_running():
            self.mpv.set_mute(self.muted)
        self.status("Muted" if self.muted else f"Volume: {self.volume}%")

    def _act_boost(self):
        self.boost = not self.boost
        if self.mpv.is_running():
            self.mpv.set_filters(self.skip_silence, self.boost)
        self.status(f"Voice boost: {'on' if self.boost else 'off'}")
        self._save_prefs()

    def _act_autoplay(self):
        self.autoplay = not self.autoplay
        self.status(f"Continue with Up Next: {'on' if self.autoplay else 'off'}")
        self._save_prefs()

    def _act_sleep_menu(self):
        self.show_sleep_menu = True
        self.sleep_cursor    = 0

    # ── Registry actions: other ──

    def _act_themes(self):
        self.show_themes  = True
        self.theme_cursor = self.current_theme

    def _act_keys(self):
        self.show_keys   = True
        self.keys_offset = 0

    def _save_prefs(self):
        save_prefs(self.THEMES[self.current_theme]["name"], self.default_speed_idx,
                   self.skip_silence,
                   self.volume, self.boost, self.autoplay)

    # ── Overlay key handlers and closers ──

    def _close_delete(self):
        self.del_file_step   = 0
        self.del_file_target = None

    def _key_delete(self, key):
        if key not in (ord("y"), ord("Y")):
            self._close_delete()
        elif self.del_file_step == 1:
            f = self.del_file_target
            if is_played(f):
                self._do_delete_file()
            else:
                self.del_file_step = 2
        else:
            self._do_delete_file()

    def _close_unsub(self):
        self.unsub_confirm = False
        self.unsub_target  = None

    def _key_unsub(self, key):
        if key in (ord("y"), ord("Y")):
            self._do_unsubscribe()
        else:
            self._close_unsub()

    def _close_sleep(self):
        self.show_sleep_menu = False

    def _key_sleep(self, key):
        options = self._sleep_options()
        if key in (curses.KEY_DOWN, ord("j")):
            self.sleep_cursor = (self.sleep_cursor + 1) % len(options)
        elif key in (curses.KEY_UP, ord("k")):
            self.sleep_cursor = (self.sleep_cursor - 1) % len(options)
        elif key in _ENTER:
            _, mins = options[min(self.sleep_cursor, len(options) - 1)]
            if mins == -1:
                self.sleep_timer_end = 0
                self.sleep_chapter   = False
                self.status("Sleep timer cancelled.")
            elif mins == -2:
                self.sleep_timer_end = 0
                self.sleep_chapter, self._sleep_target = True, None
                self.status("Sleep timer: end of chapter")
            else:
                self.sleep_chapter = False
                self.sleep_timer_end = time.time() + mins * 60
                self.status(f"Sleep timer set: {mins} min")
            self.show_sleep_menu = False
        elif key == ord("z"):
            self.show_sleep_menu = False

    def _close_keys(self):
        self.show_keys = False

    def _key_keys(self, key):
        if key == ord("?"):
            self.show_keys = False
        elif key in (curses.KEY_DOWN, ord("j")):
            self.keys_offset += 1
        elif key in (curses.KEY_UP, ord("k")):
            self.keys_offset = max(0, self.keys_offset - 1)
        elif key == curses.KEY_NPAGE:
            self.keys_offset += 10
        elif key == curses.KEY_PPAGE:
            self.keys_offset = max(0, self.keys_offset - 10)

    def _close_themes(self):
        self.show_themes = False

    def _key_themes(self, key):
        if key in (curses.KEY_DOWN, ord("j")):
            self.theme_cursor = (self.theme_cursor + 1) % len(self.THEMES)
        elif key in (curses.KEY_UP, ord("k")):
            self.theme_cursor = (self.theme_cursor - 1) % len(self.THEMES)
        elif key in _ENTER:
            self.current_theme = self.theme_cursor
            self._apply_theme(self.current_theme)
            self.show_themes   = False
            self.status(f"Theme: {self.THEMES[self.current_theme]['name']}")
            self._save_prefs()
        elif key == ord("t"):
            self.show_themes = False

    def _close_search(self):
        self.searching    = False
        self.search_query = ""

    def _close_desc(self):
        self.show_desc = False

    def _key_desc(self, key):
        if key in (curses.KEY_DOWN, ord("j")):
            self.desc_offset += 1
        elif key in (curses.KEY_UP, ord("k")):
            self.desc_offset = max(0, self.desc_offset - 1)
        elif key == ord("d"):
            self.show_desc = False

    def _has_submenu(self):
        """True if current view has a sub-menu level."""
        return self.view == self.VIEW_DISCOVER

    def _focus_next(self):
        """Tab: advance focus level."""
        if self.focus_level == self.FOCUS_CONTENT:
            self.tab_cursor  = self._current_tab_idx()
            self.focus_level = self.FOCUS_TABBAR
        elif self.focus_level == self.FOCUS_TABBAR:
            if self._has_submenu():
                self.focus_level = self.FOCUS_SUBMENU
            else:
                self.focus_level = self.FOCUS_CONTENT
        elif self.focus_level == self.FOCUS_SUBMENU:
            self.focus_level = self.FOCUS_CONTENT

    def _focus_prev(self):
        """Shift+Tab: retreat focus level."""
        if self.focus_level == self.FOCUS_CONTENT:
            if self._has_submenu():
                self.focus_level = self.FOCUS_SUBMENU
            else:
                self.tab_cursor  = self._current_tab_idx()
                self.focus_level = self.FOCUS_TABBAR
        elif self.focus_level == self.FOCUS_TABBAR:
            self.focus_level = self.FOCUS_CONTENT
        elif self.focus_level == self.FOCUS_SUBMENU:
            self.tab_cursor  = self._current_tab_idx()
            self.focus_level = self.FOCUS_TABBAR

    def _close_discover_search(self):
        """Close discover search and restore curated list."""
        self.discover_searching = False
        self.discover_query     = ""
        m = self.discover_list_mode
        self.discover_results   = self.discover_lists.get(m, [])
        self.discover_cursor    = self.discover_offset = 0

    def _handle_search_key(self, key):
        is_ep = self.view == self.VIEW_EPISODES

        if key in (curses.KEY_BACKSPACE, 127):
            self.search_query = self.search_query[:-1]
            self._update_search_results()

        elif key in (curses.KEY_ENTER, 10, 13):
            items  = self.search_results if is_ep else self.pod_search_results
            cursor = self.search_cursor  if is_ep else self.pod_search_cursor
            if items:
                item = items[cursor]
                self.searching    = False
                self.search_query = ""
                if is_ep:
                    self.play(self.current_pod, item)
                else:
                    self._load_episodes_from_feed({
                        "uuid":    item.get("uuid", ""),
                        "title":   item.get("title", ""),
                        "feedUrl": item.get("feedUrl", ""),
                    })

        elif key == curses.KEY_DOWN:
            items = self.search_results if is_ep else self.pod_search_results
            vis   = min(self.scr.getmaxyx()[0] - 10, 18)
            if is_ep:
                self.search_cursor, self.search_offset = self._scroll(self.search_cursor, self.search_offset, 1, len(items), vis)
            else:
                self.pod_search_cursor, self.pod_search_offset = self._scroll(self.pod_search_cursor, self.pod_search_offset, 1, len(items), vis)

        elif key == curses.KEY_UP:
            items = self.search_results if is_ep else self.pod_search_results
            vis   = min(self.scr.getmaxyx()[0] - 10, 18)
            if is_ep:
                self.search_cursor, self.search_offset = self._scroll(self.search_cursor, self.search_offset, -1, len(items), vis)
            else:
                self.pod_search_cursor, self.pod_search_offset = self._scroll(self.pod_search_cursor, self.pod_search_offset, -1, len(items), vis)

        elif 32 <= key <= 126:
            self.search_query += chr(key)
            self._update_search_results()

        return True

    def _handle_discover_key(self, key):
        if key in (curses.KEY_BACKSPACE, 127):
            self.discover_query = self.discover_query[:-1]
            self._update_discover_results()
        elif key in _ENTER:
            if self.discover_results:
                self._do_subscribe(self.discover_results[self.discover_cursor])
            self.discover_searching = False
        elif key == curses.KEY_DOWN:
            vis = max(1, self.scr.getmaxyx()[0] - 8)
            self.discover_cursor, self.discover_offset = self._scroll(self.discover_cursor, self.discover_offset, 1, len(self.discover_results), vis - 2)
        elif key == curses.KEY_UP:
            vis = max(1, self.scr.getmaxyx()[0] - 8)
            self.discover_cursor, self.discover_offset = self._scroll(self.discover_cursor, self.discover_offset, -1, len(self.discover_results), vis - 2)
        elif 32 <= key <= 126:
            self.discover_query += chr(key)
            self._update_discover_results()

    # ─────────────────────────────────────────
    # Navigation helpers
    # ─────────────────────────────────────────

    def _scroll(self, cursor, offset, delta, total, visible):
        if total == 0:
            return 0, 0
        cursor = max(0, min(total - 1, cursor + delta))
        if cursor < offset:
            offset = cursor
        elif cursor >= offset + visible:
            offset = cursor - visible + 1
        return cursor, offset

    def _visible_rows(self):
        h, _ = self.scr.getmaxyx()
        # Layout: row 0=header, 1=tabs, 2=separator → content starts at 3
        # Footer: 1 row always
        # Player: separator(1) + player(4) + footer already counted = 5 extra
        # Matches draw(): player_h=6 includes separator, player draws at h-player_h
        # content_h = h - 3 - player_h - 1
        player_h = player_height(h) if (self.mpv.is_running() or self.playing_ep) else 0
        return h - 3 - player_h - 1

    # ─────────────────────────────────────────
    # Startup: resume last played
    # ─────────────────────────────────────────

    def _load_last_played(self):
        """On startup, set playing_ep to the most recently played item.
        Runs in the background so the first screen appears right away."""
        def _load():
            try:
                in_prog  = self.api.in_progress()
                last_ep  = in_prog[0] if in_prog else None

                files = self.api.files()
                files.sort(key=lambda f: [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', f.get('title', ''))])
                self.files_items = files

                with_progress = [f for f in files if (f.get("playedUpTo") or 0) > 5]
                last_file = sorted(with_progress, key=lambda f: f.get("modifiedAt", ""), reverse=True)
                last_file = last_file[0] if last_file else None

                def ts(x):
                    if not x:
                        return 0
                    mod = x.get("modifiedAt") or x.get("playedUpToModified", "0")
                    try:
                        if mod and "T" in str(mod):
                            return datetime.fromisoformat(mod.replace("Z", "+00:00")).timestamp()
                        if mod and mod != "0":
                            return int(mod) / 1000
                    except Exception:
                        pass
                    return 0

                ep_ts   = ts(last_ep)
                file_ts = ts(last_file)

                if last_ep and last_file:
                    recent = last_file if (ep_ts == 0 and file_ts > 0) or file_ts > ep_ts else last_ep
                else:
                    recent = last_ep or last_file

                if not recent or self.playing_ep or self.loading_stream:
                    return  # nothing to resume, or the user already started something

                file_uuids = {f.get("uuid") for f in files}
                if recent.get("uuid") in file_uuids:
                    self.playing_pod = {"uuid": "__files__", "title": "Files"}
                else:
                    self.playing_pod = {
                        "uuid":  recent.get("podcastUuid") or recent.get("podcast_uuid") or recent.get("podcast", ""),
                        "title": recent.get("podcastTitle", ""),
                    }
                self.playing_ep = recent
                self.speed_idx  = load_speed(speed_key(self.playing_pod, recent),
                                             self.default_speed_idx)
                self.status(f"Last played: {recent.get('title', '')[:50]}")
            except Exception as e:
                self.status(f"Resume error: {e}", error=True)

        threading.Thread(target=_load, daemon=True).start()

    # ─────────────────────────────────────────
    # Main loop
    # ─────────────────────────────────────────

    def run(self):
        self.open_control()
        self.load_podcasts()
        self._load_last_played()

        while True:
            self.tick()
            self.scr.timeout(100)
            key = self.scr.getch()
            if key != -1 and not self.handle_key(key):
                break

        self.shutdown()

    def open_control(self):
        """Listen for `pocketcli pause` and friends. Optional: the player
        works the same when the socket cannot be made."""
        self._ctl = None
        path = control_path(os.getpid())
        try:
            path.unlink(missing_ok=True)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.setblocking(False)
            self._ctl = sock
        except OSError:
            pass

    def _poll_control(self):
        if not getattr(self, "_ctl", None):
            return
        try:
            data = self._ctl.recv(256)
        except OSError:
            return
        self.run_command(data.decode("utf-8", "replace"))

    def run_command(self, text):
        name, _, arg = text.strip().partition(" ")
        running = self.mpv.is_running()
        if name == "toggle":
            self._act_toggle_play()
        elif name == "play":
            if not running or self.mpv.get_paused():
                self._act_toggle_play()
        elif name == "pause":
            if running and not self.mpv.get_paused():
                self._act_toggle_play()
        elif name == "seek" and running:
            try:
                self.mpv.seek(int(arg))
            except ValueError:
                pass
        elif name == "next":
            self._skip_to_next()

    def _skip_to_next(self):
        """Play what follows the current item in Up Next, and take the current
        one out of the queue, as "next" does in the apps. Its position is kept."""
        ep, gen = self.playing_ep, self._play_gen
        uuid = (ep or {}).get("uuid", "")
        is_file = (self.playing_pod or {}).get("uuid") == "__files__"

        def _run():
            try:
                items = self._up_next_items()
            except Exception as e:
                self.status(f"Up Next failed: {self.api._err(e)}", error=True)
                return
            index, item = self._pick_next(is_file, uuid, items)
            if not item:
                self.status("Nothing next")
                return
            if gen != self._play_gen:
                return
            if index is not None:
                self.api.up_next_remove([uuid])
            self._next_cmd = (gen, item)

        threading.Thread(target=_run, daemon=True).start()

    def _play_next_command(self):
        if not getattr(self, "_next_cmd", None):
            return
        (gen, item), self._next_cmd = self._next_cmd, None
        if gen == self._play_gen and not self.loading_stream:
            self._play_queue_item(item)

    def tick(self):
        """One pass of the main loop, apart from reading the keyboard."""
        self._poll_control()
        self.mpv.poll()
        self._adopt_mpv_duration()
        self._watch_pause()
        self._write_status()
        self.draw()
        self.sync_position()
        self.check_finished()
        self._continue_up_next()
        self._play_next_command()
        self.check_sleep_timer()

    def _adopt_mpv_duration(self):
        """Keep the length mpv measured on the playing item.

        Pocket Casts can hold a wrong duration for an uploaded file (an
        audiobook of 13:37:31 listed as 13:37). Once mpv knows the real one,
        the item and its Files row use it, so the paused line, the percentage
        and the list stay right after playback stops."""
        ep = self.playing_ep
        if not ep or not self.mpv.is_running():
            return
        dur = int(self.mpv.get_duration() or 0)
        if dur <= 0 or dur == int(ep.get("duration") or 0):
            return
        ep["duration"] = dur
        for f in getattr(self, "files_items", None) or []:
            if f.get("uuid") == ep.get("uuid"):
                f["duration"] = dur

    def _watch_pause(self):
        """Sync on pause and catch up on resume, however it was done: Space,
        `pocketcli pause`, media keys through mpv-mpris, or mpv itself."""
        running = self.mpv.is_running() and not self.loading_stream
        paused  = self.mpv.get_paused() if running else None
        before  = getattr(self, "_was_paused", None)
        self._was_paused = paused
        if None in (before, paused) or paused == before:
            return
        if paused:
            self._paused_at = time.time()
            pos = self.mpv.get_position()
            if self.playing_pod and self.playing_ep and pos:
                self._remember_position(pos)
                self._push_sync(pos)
        elif self._paused_at:
            self._on_resume(self._paused_at)
            self._paused_at = None

    def _on_resume(self, paused_at):
        """After a long pause back up a little. For an uploaded file, first
        check whether another device moved on in the meantime."""
        away = time.time() - paused_at
        if away < 60:
            return
        self.last_sync = time.time()     # no periodic sync while we check
        pod, ep, gen = self.playing_pod, self.playing_ep, self._play_gen
        rewind = resume_rewind(away)
        if not ep or (pod or {}).get("uuid") != "__files__":
            if rewind:
                self.mpv.seek(-rewind)
            return

        def _check():
            moved = self._refresh_file(ep, since=paused_at)
            if gen != self._play_gen:
                return
            if moved is not None and abs(moved - self.mpv.get_position()) > 10:
                self.mpv.seek_to(max(0, moved - RESUME_REWIND))
                self.status(f"Continuing from another device: {fmt_dur(moved)}")
            elif rewind:
                self.mpv.seek(-rewind)

        threading.Thread(target=_check, daemon=True).start()

    def _refresh_file(self, file, since=None):
        """Take a newer position of a file from the server. Returns it, or
        None when ours is as recent or the server cannot be asked."""
        try:
            info = self.api.file_info(file.get("uuid"))
        except Exception:
            return None
        theirs = _millis(info.get("playedUpToModified"))
        ours   = int(since * 1000) if since else _millis(file.get("playedUpToModified"))
        if theirs <= ours + 2000:
            return None
        for key in ("playedUpTo", "playedUpToModified", "playingStatus"):
            if key in info:
                file[key] = info[key]
        return int(info.get("playedUpTo") or 0)

    def _status_snapshot(self):
        ep, pod = self.playing_ep, self.playing_pod
        running = self.mpv.is_running()
        if running:
            state = "paused" if self.mpv.get_paused() else "playing"
            pos, dur = self.mpv.get_position(), self.mpv.get_duration()
        else:
            state = "stopped"
            pos = (ep or {}).get("playedUpTo", 0) or 0
            dur = (ep or {}).get("duration", 0) or 0
        pos, dur = int(pos or 0), int(dur or 0)
        chapter = ""
        chapters = self.mpv.get_chapter_list() if running else []
        idx = self.mpv.get_chapter() if running else 0
        if chapters and 0 <= idx < len(chapters) and isinstance(chapters[idx], dict):
            chapter = clean_text(chapters[idx].get("title", ""))
        return {
            "pid":      os.getpid(),
            "state":    state if ep else "idle",
            "title":    clean_text((ep or {}).get("title", "")),
            "podcast":  clean_text((pod or {}).get("title", "")),
            "chapter":  chapter,
            "position": pos,
            "duration": dur,
            "percent":  int(pos * 100 / dur) if dur and pos <= dur else 0,
            "speed":    SPEEDS[self.speed_idx],
            "volume":   0 if self.muted else self.volume,
        }

    def _write_status(self):
        """Keep the status file for `pocketcli status` current, at most
        once a second and only when something changed."""
        now = time.time()
        if now - getattr(self, "_status_at", 0) < 1:
            return
        self._status_at = now
        snap = self._status_snapshot()
        if snap == getattr(self, "_status_last", None):
            return
        self._status_last = snap
        path = status_path()
        tmp  = path.with_name(path.name + f".{os.getpid()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            pass

    def _remove_status(self):
        try:
            path = status_path()
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("pid") == os.getpid():
                path.unlink()
        except (OSError, ValueError, AttributeError):
            pass

    def shutdown(self):
        """Final sync on exit. Waits for it, or the process would end first."""
        self._play_gen += 1
        if self.mpv.is_running():
            pos = self.mpv.get_position()
            self.mpv.quit()
            self._push_sync(pos, wait=True)
        else:
            self.mpv.quit()
        self._save_prefs()
        self._remove_status()
        if getattr(self, "_ctl", None):
            self._ctl.close()
            control_path(os.getpid()).unlink(missing_ok=True)


# ─────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────

def main(stdscr):
    token = load_token()
    if not token:
        token, err = curses_login(stdscr)
        if not token:
            try:
                curses.endwin()
            except Exception:
                pass
            print(f"Login error: {err}")
            sys.exit(1)
    api = API(token)
    tui = PocketTUI(stdscr, api)
    try:
        tui.run()
    except KeyboardInterrupt:
        tui.shutdown()


CONTENT_TYPES = {
    ".mp3": "audio/mpeg", ".m4a": "audio/x-m4a", ".m4b": "audio/x-m4b", ".aac": "audio/aac",
    ".ogg": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav",
    ".mp4": "video/mp4",
}


def media_duration(path):
    """Length in seconds by ffprobe, 0 when it cannot tell."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", os.path.abspath(path)],
            capture_output=True, text=True, timeout=60).stdout
        return int(float(out.strip()))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def cli_files(args):
    """`pocketcli files` and `pocketcli upload FILE...`. Returns the exit code."""
    command, paths = args[0], args[1:]
    if command == "upload":
        if not paths:
            print("pocketcli: upload needs a file: upload book.m4b", file=sys.stderr)
            return 2
        for path in paths:
            if not os.path.isfile(path):
                print(f"pocketcli: no such file: {path}", file=sys.stderr)
                return 2
            if Path(path).suffix.lower() not in CONTENT_TYPES:
                print(f"pocketcli: not an audio file: {path}", file=sys.stderr)
                return 2
    token = load_token()
    if not token:
        print("pocketcli: not logged in. Run 'pocketcli' first.", file=sys.stderr)
        return 1
    api = API(token)
    try:
        if command == "upload":
            have = {f.get("title") for f in api.files()}
            for path in paths:
                title = Path(path).name
                if title in have:
                    print(f"Skipped, already in your files: {title}")
                    continue
                used, total = api.files_usage()
                if total and used + os.path.getsize(path) > total:
                    print(f"pocketcli: not enough space for {title}", file=sys.stderr)
                    return 1

                def _progress(sent, size, name=clean_text(title)):
                    if sys.stdout.isatty():
                        print(f"\r{sent * 100 // max(1, size):3d}%  {name}", end="", flush=True)

                api.upload_file(path, title, CONTENT_TYPES[Path(path).suffix.lower()],
                                media_duration(path), _progress)
                have.add(title)
                print(("\r" if sys.stdout.isatty() else "") + f"Uploaded: {clean_text(title)}")
        else:
            for f in sorted(api.files(), key=lambda f: f.get("title", "")):
                print(f"{fmt_dur(f.get('duration')):>9}  {clean_text(f.get('title', ''))}")
        used, total = api.files_usage()
        print(f"{fmt_size(used)} of {fmt_size(total)} used")
    except KeyboardInterrupt:
        print("\npocketcli: stopped", file=sys.stderr)
        return 130
    except (AuthExpired, httpx.HTTPError, RuntimeError, OSError, ValueError) as e:
        print(f"\npocketcli: {e}", file=sys.stderr)
        return 1
    return 0


USAGE = f"""pocketcli {VERSION} - terminal client for Pocket Casts

Usage: pocketcli [option]

  (no option)   start the player
  status        what is playing, in one line (for status bars)
  status --json the same as JSON
  status --watch
                print it again each time it changes (also with --json)
  play, pause, toggle
                control the running player
  next          skip to the next item in Up Next
  seek SECONDS  jump forward, or back with a negative number: seek -30
  files         list your uploaded files and the space used
  upload FILE...
                upload audiobooks or audio to your Pocket Casts files
  --keys        print the keymap as Markdown
  --logout      forget the saved login
  --version     print the version
  --help        show this help
"""


def cli(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        opt = args[0]
        if opt == "status" and "--watch" in args[1:]:
            watch_status("--json" in args[1:])
        elif opt in ("files", "upload"):
            return cli_files(args)
        elif opt in CONTROL_COMMANDS:
            command = opt
            if opt == "seek":
                if len(args) < 2 or not re.fullmatch(r"[+-]?\d+", args[1]):
                    print("pocketcli: seek needs a number of seconds, like seek 30 or seek -30",
                          file=sys.stderr)
                    return 2
                command = f"seek {int(args[1])}"
            err = send_command(command)
            if err:
                print(f"pocketcli: {err}", file=sys.stderr)
                return 1
        elif opt == "status":
            st = read_status()
            if "--json" in args[1:]:
                print(json.dumps(st, ensure_ascii=False))
            else:
                print(status_line(st))
        elif opt in ("--version", "-V"):
            print(f"pocketcli {VERSION} ({BUILD})")
        elif opt in ("--help", "-h"):
            print(USAGE, end="")
        elif opt == "--keys":
            print(keymap_markdown())
        elif opt == "--logout":
            try:
                CONFIG_FILE.unlink()
                print("Logged out.")
            except FileNotFoundError:
                print("Not logged in.")
        else:
            print(f"pocketcli: unknown option {opt}\n\n{USAGE}", end="", file=sys.stderr)
            return 2
        return 0

    # The player needs a real terminal: piped or redirected, curses would
    # write escape codes into a file or fail with a cryptic error
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("pocketcli: the player needs a terminal (stdin and stdout must be a TTY)",
              file=sys.stderr)
        return 1

    # Without this curses waits a full second after Esc before reporting it
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(cli())
