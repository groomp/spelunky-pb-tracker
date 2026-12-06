"""
Runs the PB tracker: serves index.html (and its JSON data file), relays
live category data from HD Toolbox, and reads Spelunky.exe's own live
game state directly to build per-area split data - all from one process
on one port.

Why a relay is needed for category data: HD Toolbox's own websocket server
(ws://localhost:4225/ws/category) only accepts connections whose Origin
header is exactly "http://localhost:4225" - a built-in anti-DNS-rebinding
check. A page served from anywhere else (including this one, on a
different port) gets rejected by browser-enforced rules before it ever
reaches our code. A plain script has no such restriction (only browsers
auto-attach and lock down the Origin header), so this script connects to
HD Toolbox itself and re-broadcasts what it receives to the page over a
connection with no origin restriction of its own.

The per-area split feed is NOT relayed from HD Toolbox's own Run Tracker
(ws://localhost:4225/ws/session) - see game_reader.py's own docstring for
why: that tracker only records an area as complete when a poll happens to
catch one specific, narrow screen state, and silently (and permanently)
drops it otherwise. game_reader.py reads the game's own live state
directly instead, with that specific bug fixed.

Usage: double-click run.bat, or `python server.py`. Then open
http://localhost:4226 in a browser (or add it as an OBS browser source).
Leave this window open while you play.
"""

import asyncio
import ctypes
import json
import mimetypes
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

# A windowed build (console=False in PBTracker.spec) has no console at
# all. On PyInstaller < 6 that left sys.stdout/stderr as None, crashing
# the first bare print() (this app's whole logging mechanism); 6.x
# instead silently discards writes to a null stream, which no longer
# crashes but also throws every diagnostic away. GetConsoleWindow()==0
# is the actual OS-level "no console attached" check, independent of
# either behavior - redirect both streams to a log file next to the exe
# before anything else (including imports below) gets a chance to
# print. Plain `python server.py` and console=True dev builds have a
# real console window, so this is a no-op for them.
if getattr(sys, "frozen", False) and ctypes.windll.kernel32.GetConsoleWindow() == 0:
    _log_file = open(Path(sys.executable).parent / "server.log", "w", buffering=1, encoding="utf-8")
    sys.stdout = _log_file
    sys.stderr = _log_file

import websockets
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

import mossranking
import tray_icon

try:
    import game_reader
except Exception as e:  # pragma: no cover - defensive only
    # A broken/missing pymem install (wrong VC++ redistributable, etc.)
    # shouldn't take down category tracking and everything else - just
    # run without live per-area splits, the same as HD Toolbox's own Run
    # Tracker simply not being open used to behave.
    game_reader = None
    print(f"Live per-area splits unavailable (game_reader failed to load: {e})")

try:
    import keyboard
except Exception as e:  # pragma: no cover - defensive only
    # Global hotkeys for the Shop Counter overlay (see combo_hotkeys
    # below) are a nice-to-have, not core functionality - degrade to
    # "hotkeys just don't fire" rather than taking down the whole app if
    # this fails to import (e.g. a locked-down machine where the global
    # low-level keyboard hook can't be installed).
    keyboard = None
    print(f"Global Shop Counter hotkeys unavailable (keyboard failed to load: {e})")

mimetypes.add_type("image/webp", ".webp")  # not registered on all Python builds

HD_TOOLBOX_WS = "ws://localhost:4225/ws/category"
# Only ever read for its own "runs" counter (see hd_toolbox_runs_loop) -
# NOT for the per-area run_state this same feed also carries, which is
# exactly the feed this file's own module docstring explains not to trust
# for that (a different, narrower bug than anything to do with "runs").
HD_TOOLBOX_SESSION_WS = "ws://localhost:4225/ws/session"
HD_TOOLBOX_ORIGIN = "http://localhost:4225"
HOST = "localhost"
PORT = 4226
WS_PATH = "/ws"

# Lets a second launch of the exe act as a close button, same as the
# tray icon's own Quit - without this, starting a second copy while one
# is already running just fails with a "port already in use" error
# instead of doing anything useful.
MUTEX_NAME = "PBTrackerSingleInstanceMutex"
QUIT_EVENT_NAME = "PBTrackerQuitEvent"
ERROR_ALREADY_EXISTS = 183

# Bumped on every tagged GitHub release - the single source of truth both
# for what's shown next to the dashboard's own title and for what
# "CheckForUpdate" compares against the latest release tag.
VERSION = "1.5.2"
GITHUB_REPO = "groomp/spelunky-pb-tracker"
GITHUB_LATEST_RELEASE_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_USER_AGENT = "PBTracker-UpdateCheck"

# When bundled by PyInstaller (--onefile), bundled read-only assets
# (index.html, reference_splits.json, ...) are extracted to a temp dir at
# sys._MEIPASS, not next to the exe - but files we write at runtime
# (exported_pbs.json) need to live next to the actual exe so they survive
# after the temp dir is cleaned up on exit. Plain `python server.py` has
# neither distinction: both are just this script's own directory.
if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(sys._MEIPASS)
    APP_DIR = Path(sys.executable).parent
else:
    BUNDLE_DIR = Path(__file__).parent
    APP_DIR = BUNDLE_DIR

STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/dev.html": "dev.html",
    "/reference_splits.json": "reference_splits.json",
    "/preview_bg.webp": "preview_bg.webp",
    "/frog.ico": "frog.ico",
    # Manual OBS tally overlay for 1-2 shop item combos (see "Shop Counter
    # Link" in index.html) - served locally instead of a claude.ai artifact
    # link so it works for anyone running this exe, not just this account.
    "/combo_tally.html": "combo_tally.html",
    "/combo_teleporter.png": "combo_teleporter.png",
    "/combo_compass.png": "combo_compass.png",
    "/combo_jetpack.png": "combo_jetpack.png",
    "/combo_mattock.png": "combo_mattock.png",
    # Standalone Moss Points Milestone overlay (see "Moss Points Milestones"
    # in index.html's Extras section) - its own separate OBS Browser
    # Source/Scene, same reasoning as combo_tally.html above, so the player
    # controls exactly when it's shown (switching to that scene) instead of
    # it being baked into the main always-on overlay.
    "/moss_milestone.html": "moss_milestone.html",
    # Standalone BRB (Be Right Back) screen (see "BRB Screen" in
    # index.html's Extras section) - same reasoning as the two above: its
    # own OBS source so switching to it is the player's own call, not
    # something baked into the always-on overlay.
    "/brb_screen.html": "brb_screen.html",
    # Sound effects for moss_milestone.html's milestone sequence (points
    # roll chime/cha-ching, rank-up jelly-get, badge-reveal door stinger).
    "/sounds/chime.wav": "sounds/chime.wav",
    "/sounds/chaching.wav": "sounds/chaching.wav",
    "/sounds/jelly_get.wav": "sounds/jelly_get.wav",
    "/sounds/doorcrack.wav": "sounds/doorcrack.wav",
    "/sounds/doorcrack2.wav": "sounds/doorcrack2.wav",
    "/sounds/secret.wav": "sounds/secret.wav",
}

clients = set()
# Tracked separately per upstream feed - a single shared "latest message"
# would let whichever feed happened to update last clobber the other, so a
# newly-connecting client could miss its initial category OR session state.
latest_category_message = None
latest_session_message = None
# moss_milestone.html used to be the sole owner of its own playback queue
# (its own mossMilestoneQueue), which meant index.html's "View Milestone
# Queue" panel was blind to anything queued while that page wasn't even
# loaded - OBS's "Shutdown source when not visible" unloads it entirely
# between scene switches, so nothing existed to report state until the
# player actually switched to that scene. The server now also keeps its
# own authoritative list of not-yet-finished milestones - every
# "MossMilestone" appends to it (see that handler), every
# "MossMilestoneItemDone" (sent by moss_milestone.html once a sequence it
# was playing actually finishes) removes from it - so index.html always
# has something to show regardless of whether the overlay page exists
# right now, and a freshly-(re)loaded moss_milestone.html can replay the
# whole backlog instead of just the single latest item (see ws_handler).
# Each entry is {"id", "data"}; ids are assigned here (not by
# moss_milestone.html) so both this list and moss_milestone.html's own
# queue/dismiss can refer to the exact same item.
moss_milestone_queue = []
moss_milestone_id_counter = 0
EXPORT_PATH = APP_DIR / "exported_pbs.json"
# Same idea as EXPORT_PATH, for hand-tweaked WR Splits overrides instead of
# PBs - see the "SaveWrSplits" handler below.
EXPORT_PATH_WR = APP_DIR / "exported_wr_splits.json"
# Same idea as EXPORT_PATH_WR, for the per-level breakdown that rides along
# with "Load WR Splits" (see the "LoadDefaultWrSplits" handler below) - no
# hand-editing of this one, it's only ever written wholesale from the
# bundled default_wr_level_breakdown.json.
EXPORT_PATH_WR_LEVELS = APP_DIR / "exported_wr_level_breakdown.json"
# Same idea as EXPORT_PATH, for the BRB screen's player card (badge/rank/
# points/username) - see the "SaveProfileCard" handler below. index.html
# pushes this every time a sync/refresh actually changes one of those
# fields, so brb_screen.html (its own separate OBS source, same reasoning
# as combo_tally.html/moss_milestone.html) has something to show on load
# without needing its own MossRanking sync UI at all.
EXPORT_PATH_PROFILE = APP_DIR / "exported_profile_card.json"

# Request: "i want to add my own custom hot keys" for the Shop Counter
# overlay (combo_tally.html), bound from the dashboard (index.html) - and
# "anyway to do the hotkeys even if its just open on obs browser source,
# without the webpage open" - so these are real OS-level global hotkeys
# (via the `keyboard` package's own background hook, not a page-focus-
# dependent JS keydown listener), registered here in the server process
# and relayed to every connected overlay page as a "ComboBump" message.
# action_id -> key string in `keyboard`'s own hotkey syntax (e.g. "f13",
# "ctrl+shift+j") - persisted so bindings survive a restart. Deliberately
# excludes run_total: "runs shouldnt be editable" - there is no action id
# for it, so it can never be bound here even by hand-editing this file
# with an unexpected key.
COMBO_HOTKEYS_PATH = APP_DIR / "combo_hotkeys.json"
COMBO_ACTION_TARGETS = {
    "teleporter_plus": ("teleporter", 1),
    "teleporter_minus": ("teleporter", -1),
    "teleporter_compass_plus": ("teleporter_compass", 1),
    "teleporter_compass_minus": ("teleporter_compass", -1),
    "jetpack_teleporter_plus": ("jetpack_teleporter", 1),
    "jetpack_teleporter_minus": ("jetpack_teleporter", -1),
    "jetpack_teleporter_compass_plus": ("jetpack_teleporter_compass", 1),
    "jetpack_teleporter_compass_minus": ("jetpack_teleporter_compass", -1),
    # "No Teleporter" shop mode (request: "add a new option for manual shop
    # tracker, that lets you choose between teleporter / no teleporter
    # shops") - a second, independent set of combo rows, toggled via
    # combo_overlay_settings' shop_combo_mode below rather than ever mixed
    # with the teleporter rows above.
    "jetpack_plus": ("jetpack", 1),
    "jetpack_minus": ("jetpack", -1),
    "jetpack_mattock_plus": ("jetpack_mattock", 1),
    "jetpack_mattock_minus": ("jetpack_mattock", -1),
    "jetpack_mattock_compass_plus": ("jetpack_mattock_compass", 1),
    "jetpack_mattock_compass_minus": ("jetpack_mattock_compass", -1),
}

# Request: "add a hotkey to reset it" (runs since last jetpack+teleporter+
# compass combo, see combo_tally.html's own JTC_RUNS_SINCE_KEY) - a
# reset-only action, not a +1/-1 delta like COMBO_ACTION_TARGETS above, so
# it gets its own dict/branch in _apply_combo_hotkeys instead of
# overloading that one's (row_key, delta) shape with a sentinel.
COMBO_RESET_TARGETS = {
    "jtc_runs_since_reset": "jtc_runs_since",
}


def _load_combo_hotkeys():
    try:
        data = json.loads(COMBO_HOTKEYS_PATH.read_text(encoding="utf-8"))
        return {
            k: v for k, v in data.items()
            if (k in COMBO_ACTION_TARGETS or k in COMBO_RESET_TARGETS) and v
        }
    except Exception:
        return {}


combo_hotkeys = _load_combo_hotkeys()


def _apply_combo_hotkeys(loop):
    """(Re)installs the global hotkeys from the current combo_hotkeys
    dict. Full unhook + re-add every time, rather than diffing - simpler,
    and this process never registers any other global hotkey that
    unhook_all_hotkeys() could clobber."""
    if keyboard is None:
        return
    try:
        # Raises AttributeError on this installed version when called
        # before any hotkey has ever been registered (its internal
        # _listener.blocking_hotkeys doesn't exist yet) - harmless no-op
        # in that case, nothing to unhook.
        keyboard.unhook_all_hotkeys()
    except Exception:
        pass
    for action_id, key_string in combo_hotkeys.items():
        target = COMBO_ACTION_TARGETS.get(action_id)
        if target is not None:
            row_key, delta = target

            def handler(row_key=row_key, delta=delta):
                # Runs on `keyboard`'s own internal hook thread, not the
                # asyncio loop - hop back over to broadcast safely.
                message = json.dumps({"type": "ComboBump", "data": {"key": row_key, "delta": delta}})
                asyncio.run_coroutine_threadsafe(broadcast(message, "combo_bump"), loop)
        else:
            reset_key = COMBO_RESET_TARGETS.get(action_id)
            if reset_key is None:
                continue

            def handler(reset_key=reset_key):
                message = json.dumps({"type": "ComboBump", "data": {"key": reset_key, "reset": True}})
                asyncio.run_coroutine_threadsafe(broadcast(message, "combo_bump"), loop)

        try:
            keyboard.add_hotkey(key_string, handler)
        except Exception as e:
            print(f"Failed to register hotkey {key_string!r} for {action_id}: {e}")


# Request: "add a checkbox, to include run total? include wins?" - lets
# the dashboard hide either auto-tracked row on the overlay (e.g. a
# layout that only wants the combo tallies) without losing the counts
# themselves, which keep updating in the background either way.
# totals_above (request: "a new checkbox that allows them to decide
# whether the totals go above or below the shop counts") - True puts
# run_total/wins above the four combo rows, False puts them below.
COMBO_OVERLAY_SETTINGS_PATH = APP_DIR / "combo_overlay_settings.json"
COMBO_OVERLAY_SETTINGS_DEFAULTS = {
    "show_run_total": True,
    "show_wins": True,
    "totals_above": True,
    "show_jtc_runs_since": True,
    # Request: "make the inside a dragdown menu with several options on
    # how to call this" - a string setting (not bool like the others
    # above), so _coerce_combo_overlay_setting below picks the right
    # coercion per key based on its own default's type instead of
    # hardcoding bool() for everything.
    "jtc_runs_since_label": "icons",
    # "add a new option for manual shop tracker, that lets you choose
    # between teleporter / no teleporter shops" - which of the two combo
    # row sets (COMBO_ACTION_TARGETS above has both) the overlay/hotkey
    # table currently shows. "teleporter" is the original 4-row set;
    # "no_teleporter" is the new jetpack/jetpack+mattock/jetpack+mattock+
    # compass set.
    "shop_combo_mode": "teleporter",
}
JTC_RUNS_SINCE_LABEL_OPTIONS = {"icons", "trifecta", "god_shop"}
SHOP_COMBO_MODE_OPTIONS = {"teleporter", "no_teleporter"}


def _coerce_combo_overlay_setting(key, value):
    default = COMBO_OVERLAY_SETTINGS_DEFAULTS[key]
    if isinstance(default, bool):
        return bool(value)
    if key == "jtc_runs_since_label":
        return value if value in JTC_RUNS_SINCE_LABEL_OPTIONS else default
    if key == "shop_combo_mode":
        return value if value in SHOP_COMBO_MODE_OPTIONS else default
    return value


def _load_combo_overlay_settings():
    try:
        data = json.loads(COMBO_OVERLAY_SETTINGS_PATH.read_text(encoding="utf-8"))
        settings = dict(COMBO_OVERLAY_SETTINGS_DEFAULTS)
        settings.update({
            k: _coerce_combo_overlay_setting(k, v) for k, v in data.items()
            if k in COMBO_OVERLAY_SETTINGS_DEFAULTS
        })
        return settings
    except Exception:
        return dict(COMBO_OVERLAY_SETTINGS_DEFAULTS)


combo_overlay_settings = _load_combo_overlay_settings()

# Overwritten by a "Refresh World Records" scrape (see handle_client_message)
# - served in place of the bundled world_records.json whenever it exists,
# so a refresh survives this run without needing to touch the bundled
# (and, when frozen, not reliably writable) copy.
WORLD_RECORDS_CACHE_PATH = APP_DIR / "world_records_cache.json"


def serve_static(path):
    filename = STATIC_FILES.get(path)
    if filename is None:
        return Response(404, "Not Found", Headers(), b"Not found")
    data = (BUNDLE_DIR / filename).read_bytes()
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    headers = Headers()
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(len(data))
    return Response(200, "OK", headers, data)


def serve_exported_pbs():
    # Unlike STATIC_FILES (bundled, read-only, served from BUNDLE_DIR),
    # this is written at runtime into APP_DIR - every connecting client
    # fetches it on load (see loadServerPBs() in index.html) so a browser
    # that never had PB data saved into ITS OWN localStorage - most
    # notably OBS's browser source, a separate browser engine from
    # whatever you use for the dashboard - still starts from whatever was
    # last saved anywhere, instead of empty.
    data = EXPORT_PATH.read_bytes() if EXPORT_PATH.exists() else b"{}"
    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(data))
    return Response(200, "OK", headers, data)


def serve_exported_profile_card():
    # Same idea as serve_exported_pbs, for the BRB screen's player card.
    data = EXPORT_PATH_PROFILE.read_bytes() if EXPORT_PATH_PROFILE.exists() else b"{}"
    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(data))
    return Response(200, "OK", headers, data)


def serve_exported_wr_splits():
    # Same idea as serve_exported_pbs, for hand-tweaked WR Splits overrides
    # instead of PBs - with one difference: WR splits are a shared,
    # community fact (not personal data like a PB), so a fresh install
    # with no local override yet falls back to default_wr_splits.json - a
    # bundled, read-only snapshot of real WR splits shipped with the exe -
    # instead of empty. The moment a player edits any WR split locally,
    # EXPORT_PATH_WR gets created with the full set (defaults plus their
    # own edit - see saveWrSplits' own push, which always sends the whole
    # object) and takes over from then on, same as any other local
    # override.
    if EXPORT_PATH_WR.exists():
        data = EXPORT_PATH_WR.read_bytes()
    else:
        default_path = BUNDLE_DIR / "default_wr_splits.json"
        data = default_path.read_bytes() if default_path.exists() else b"{}"
    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(data))
    return Response(200, "OK", headers, data)


def serve_exported_wr_level_breakdown():
    # Same idea as serve_exported_wr_splits, for the per-level breakdown
    # that rides along with it - falls back to the bundled
    # default_wr_level_breakdown.json until "Load WR Splits" is ever
    # clicked (see the "LoadDefaultWrSplits" handler below), same as the
    # per-world splits do.
    if EXPORT_PATH_WR_LEVELS.exists():
        data = EXPORT_PATH_WR_LEVELS.read_bytes()
    else:
        default_path = BUNDLE_DIR / "default_wr_level_breakdown.json"
        data = default_path.read_bytes() if default_path.exists() else b"{}"
    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(data))
    return Response(200, "OK", headers, data)


def serve_world_records():
    # Prefers whatever "Refresh World Records" last scraped (see
    # handle_client_message) over the bundled baseline - same reasoning as
    # serve_exported_pbs, just read-through instead of always-runtime since
    # most runs never trigger a refresh at all.
    if WORLD_RECORDS_CACHE_PATH.exists():
        data = WORLD_RECORDS_CACHE_PATH.read_bytes()
    else:
        data = (BUNDLE_DIR / "world_records.json").read_bytes()
    headers = Headers()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(data))
    return Response(200, "OK", headers, data)


def read_world_records_groups():
    """Whatever /world_records.json would currently serve, parsed - the
    baseline a refresh's diff is computed against."""
    try:
        path = WORLD_RECORDS_CACHE_PATH if WORLD_RECORDS_CACHE_PATH.exists() else (BUNDLE_DIR / "world_records.json")
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def read_wr_splits_override():
    """The local WR splits override (exported_wr_splits.json) if one
    exists, parsed - {} otherwise. Used by RefreshWorldRecords to
    backfill it from the bundled defaults without reading through
    serve_exported_wr_splits's own bundled-fallback behavior, which
    would mask whether a (possibly near-empty) local override already
    exists."""
    if not EXPORT_PATH_WR.exists():
        return {}
    try:
        return json.loads(EXPORT_PATH_WR.read_text(encoding="utf-8"))
    except Exception:
        return {}


def flatten_world_records(groups):
    """Every category across every group, in one dict - category names
    are unique across groups, so this is lossless. Shared by
    diff_world_records below and the "ProjectPbRank" handler, which only
    needs to look a single category's own WR entry (time + slug) up by
    name, not iterate group-by-group itself."""
    flat = {}
    for entries in groups.values():
        flat.update(entries)
    return flat


def diff_world_records(old_groups, new_groups):
    """Flattens both (category names are unique across groups) and reports
    every category that's new or whose WR time/player changed since the
    last scrape - what the "Refresh World Records" button's status line
    summarizes."""
    old_flat = flatten_world_records(old_groups)
    new_flat = flatten_world_records(new_groups)
    changes = []
    for category, entry in new_flat.items():
        old_entry = old_flat.get(category)
        if old_entry is None:
            changes.append({
                "category": category, "kind": "new",
                "time": entry.get("time"), "player": entry.get("player"),
            })
        elif old_entry.get("time") != entry.get("time") or old_entry.get("player") != entry.get("player"):
            changes.append({
                "category": category, "kind": "updated",
                "oldTime": old_entry.get("time"), "oldPlayer": old_entry.get("player"),
                "time": entry.get("time"), "player": entry.get("player"),
            })
    return changes


def _parse_version(version_str):
    """"v1.2.3" or "1.2.3" -> (1, 2, 3), for a simple tuple comparison -
    good enough since every tag this project has ever used follows that
    exact shape."""
    cleaned = version_str.strip().lstrip("vV")
    parts = []
    for p in cleaned.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            break
    return tuple(parts)


def _fetch_latest_release():
    """Hits GitHub's own "latest release" API - blocking, so only ever
    called via asyncio.to_thread. Returns (tag_name, html_url, asset_url)
    for the PBTracker.exe asset, raising on any failure (no release, no
    matching asset, network error, ...)."""
    req = urllib.request.Request(
        GITHUB_LATEST_RELEASE_URL,
        headers={"User-Agent": GITHUB_USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    tag_name = data["tag_name"]
    html_url = data.get("html_url", f"https://github.com/{GITHUB_REPO}/releases/latest")
    asset_url = None
    for asset in data.get("assets", []):
        if asset.get("name") == "PBTracker.exe":
            asset_url = asset.get("browser_download_url")
            break
    if asset_url is None:
        raise ValueError("Latest release has no PBTracker.exe asset")
    return tag_name, html_url, asset_url


def _download_and_apply_update(asset_url):
    """Downloads the new exe next to the running one, then spawns a
    detached helper .bat that waits for THIS process to exit (Windows
    won't let anything overwrite an exe file while it's still running as
    a process), swaps it into place, relaunches it, and deletes itself.
    Only ever called when frozen (getattr(sys, "frozen", False)) -
    "the running exe" is meaningless otherwise."""
    current_exe = Path(sys.executable)
    new_exe = current_exe.with_name(current_exe.stem + "_new.exe")
    req = urllib.request.Request(asset_url, headers={"User-Agent": GITHUB_USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r:
        new_exe.write_bytes(r.read())

    helper_bat = current_exe.with_name("_pbtracker_update.bat")
    pid = os.getpid()
    helper_bat.write_text(
        "@echo off\r\n"
        ":waitloop\r\n"
        f"tasklist /FI \"PID eq {pid}\" 2>NUL | find \"{pid}\" >NUL\r\n"
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >NUL\r\n"
        "  goto waitloop\r\n"
        ")\r\n"
        f"move /Y \"{new_exe}\" \"{current_exe}\"\r\n"
        f"start \"\" \"{current_exe}\"\r\n"
        "del \"%~f0\"\r\n",
        encoding="utf-8",
    )
    # CREATE_NO_WINDOW (a hidden console), not DETACHED_PROCESS (no console
    # at all) - confirmed by testing that tasklist | find inside the bat
    # above just hangs forever with no console to run in whatsoever.
    subprocess.Popen(
        ["cmd.exe", "/c", str(helper_bat)],
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )


async def refresh_world_records():
    """The actual work behind the "Refresh World Records" button - also
    run as part of applying a self-update (see the "ApplyUpdate" handler)
    so a fresh install always starts from current WR times/splits instead
    of whatever was last cached, without the player needing to remember to
    click Refresh afterward too. Returns a dict matching the
    "WorldRecordsRefreshed" websocket message shape."""
    old_groups = read_world_records_groups()
    # Blocking network I/O (6 category-page fetches) - off the event loop
    # for the same reason as SyncMossRanking's own scrape.
    new_groups = await asyncio.to_thread(mossranking.scrape_world_records)
    changes = diff_world_records(old_groups, new_groups)
    WORLD_RECORDS_CACHE_PATH.write_text(json.dumps(new_groups, indent=2))

    # Backfills anything missing from the local WR splits override
    # (exported_wr_splits.json) using the bundled defaults, same
    # category-by-category, key-by-key gap-filling as mergeMossRankingData
    # does for PBs - never touches a category/key the override already has
    # (an older local file with an empty {} in it - created the moment
    # this exact refresh last ran on an older version and found ANY WR
    # change worth clearing an override for - would otherwise permanently
    # shadow a newer, better bundled default forever, since the override
    # always wins once the file exists at all, no matter how old).
    wr_splits_added = 0
    wr_splits = read_wr_splits_override()
    default_path = BUNDLE_DIR / "default_wr_splits.json"
    if default_path.exists():
        try:
            defaults = json.loads(default_path.read_text(encoding="utf-8"))
        except Exception:
            defaults = {}
        for category, default_splits in defaults.items():
            current = wr_splits.setdefault(category, {})
            for key, value in default_splits.items():
                if key not in current:
                    current[key] = value
                    wr_splits_added += 1
            if not current:
                del wr_splits[category]
    if wr_splits_added:
        EXPORT_PATH_WR.write_text(json.dumps(wr_splits, indent=2))

    result = {"ok": True, "groups": new_groups, "changes": changes}
    if wr_splits_added:
        result["wrSplits"] = wr_splits
    return result


async def process_request(connection, request):
    # request.path includes the query string (e.g. "/?transparent"); strip it
    # before matching routes/files, which only care about the path itself.
    path = request.path.split("?", 1)[0]
    if path == WS_PATH:
        return None  # let the websocket handshake proceed
    if path == "/exported_pbs.json":
        return serve_exported_pbs()
    if path == "/exported_profile_card.json":
        return serve_exported_profile_card()
    if path == "/exported_wr_splits.json":
        return serve_exported_wr_splits()
    if path == "/exported_wr_level_breakdown.json":
        return serve_exported_wr_level_breakdown()
    if path == "/world_records.json":
        return serve_world_records()
    return serve_static(path)


async def handle_client_message(websocket, message):
    try:
        msg = json.loads(message)
    except ValueError:
        return
    msg_type = msg.get("type")

    if msg_type == "SavePBs":
        try:
            data = msg.get("data", {})
            EXPORT_PATH.write_text(json.dumps(data, indent=2))
            print(f"Saved PB data to {EXPORT_PATH.name}")
            await websocket.send(json.dumps({"type": "SaveAck", "ok": True}))
            # Every OTHER connected client - e.g. an OBS browser source,
            # which has its own separate localStorage from wherever this
            # save came from - gets the change live instead of only the
            # next time it happens to reload and fetch exported_pbs.json.
            others = clients - {websocket}
            if others:
                update_msg = json.dumps({"type": "PBsUpdated", "data": data})
                await asyncio.gather(
                    *(client.send(update_msg) for client in others), return_exceptions=True
                )
        except Exception as e:
            print(f"Failed to save PB data: {e}")
            await websocket.send(json.dumps({"type": "SaveAck", "ok": False, "error": str(e)}))

    elif msg_type == "SaveWrSplits":
        # Same idea as SavePBs just above, for hand-tweaked WR Splits
        # overrides instead of PBs.
        try:
            data = msg.get("data", {})
            EXPORT_PATH_WR.write_text(json.dumps(data, indent=2))
            print(f"Saved WR split overrides to {EXPORT_PATH_WR.name}")
            await websocket.send(json.dumps({"type": "SaveAck", "ok": True}))
            others = clients - {websocket}
            if others:
                update_msg = json.dumps({"type": "WrSplitsUpdated", "data": data})
                await asyncio.gather(
                    *(client.send(update_msg) for client in others), return_exceptions=True
                )
        except Exception as e:
            print(f"Failed to save WR split overrides: {e}")
            await websocket.send(json.dumps({"type": "SaveAck", "ok": False, "error": str(e)}))

    elif msg_type == "SaveProfileCard":
        # Pushed by index.html whenever a sync/refresh actually changes the
        # synced rank/points/badge/username (not every websocket message -
        # see its own sendProfileCardToServer) - persisted the same way as
        # SavePBs above, so brb_screen.html's own fetch-on-load
        # (loadServerPBs-style) always has the latest card even if it
        # loads before index.html ever reconnects this session.
        try:
            data = msg.get("data", {})
            EXPORT_PATH_PROFILE.write_text(json.dumps(data, indent=2))
            await broadcast(json.dumps({"type": "ProfileCard", "data": data}), "profile_card")
        except Exception as e:
            print(f"Failed to save profile card: {e}")

    elif msg_type == "RequestRecentRuns":
        # brb_screen.html's own request for its "Recent Runs" list (see
        # mossranking.scrape_recent_runs) - a request/response round trip
        # like ProjectPbRank/RefreshMossTotal above, not broadcast or
        # cached, since it's only ever useful to whichever client asked.
        user_id = msg.get("userId")
        print(f"Fetching recent runs for user ID {user_id!r}...")
        try:
            if not user_id:
                raise ValueError("No user ID known for this profile yet.")
            runs = await asyncio.to_thread(mossranking.scrape_recent_runs, user_id)
            print(f"  -> {len(runs)} recent run(s) found")
            await websocket.send(json.dumps({"type": "RecentRuns", "ok": True, "runs": runs}))
        except Exception as e:
            print(f"  -> recent runs fetch failed: {e}")
            await websocket.send(json.dumps({"type": "RecentRuns", "ok": False, "error": str(e)}))

    elif msg_type == "LoadDefaultWrSplits":
        # Destructive, unlike RefreshWorldRecords' own backfill (which
        # only ever fills gaps and never overwrites a value that's
        # already there, local edits included) - this throws out whatever
        # WR splits override exists on this machine entirely, hand-typed/
        # estimated ones included, and replaces it outright with
        # whatever's bundled as THIS version's own default_wr_splits.json.
        # For players stuck on a stale/wrong split set an old version
        # already wrote to their own override file, which Refresh alone
        # can never touch since every value in it already "exists".
        print("Loading official WR splits (full overwrite)...")
        try:
            default_path = BUNDLE_DIR / "default_wr_splits.json"
            defaults = json.loads(default_path.read_text(encoding="utf-8")) if default_path.exists() else {}
            EXPORT_PATH_WR.write_text(json.dumps(defaults, indent=2))
            print(f"  -> wrote {len(defaults)} categories to {EXPORT_PATH_WR.name}")
            # Same bundled-defaults-full-overwrite deal as the per-world
            # splits above, for whichever categories also have a per-level
            # breakdown recorded (see default_wr_level_breakdown.json) -
            # most won't yet, that's fine, the client treats a missing
            # category as "no level breakdown available" same as a PB
            # that was never live-tracked.
            level_default_path = BUNDLE_DIR / "default_wr_level_breakdown.json"
            level_defaults = (
                json.loads(level_default_path.read_text(encoding="utf-8"))
                if level_default_path.exists() else {}
            )
            EXPORT_PATH_WR_LEVELS.write_text(json.dumps(level_defaults, indent=2))
            print(f"  -> wrote {len(level_defaults)} categories to {EXPORT_PATH_WR_LEVELS.name}")
            await websocket.send(json.dumps({
                "type": "WrSplitsLoaded", "ok": True, "data": defaults, "levelBreakdown": level_defaults,
            }))
            others = clients - {websocket}
            if others:
                update_msg = json.dumps({
                    "type": "WrSplitsUpdated", "data": defaults, "levelBreakdown": level_defaults,
                })
                await asyncio.gather(
                    *(client.send(update_msg) for client in others), return_exceptions=True
                )
        except Exception as e:
            print(f"  -> load failed: {e}")
            await websocket.send(json.dumps({"type": "WrSplitsLoaded", "ok": False, "error": str(e)}))

    elif msg_type == "SyncMossRanking":
        profile_input = msg.get("profile", "")
        print(f"Syncing Moss Ranking profile: {profile_input!r}")
        try:
            # resolve_user_id and scrape_profile both do blocking network
            # I/O (resolving a username takes a request of its own) - run
            # them off the event loop so the HD Toolbox relay and other
            # clients aren't stalled while they fetch.
            user_id = await asyncio.to_thread(mossranking.resolve_user_id, profile_input)
            pbs, username, rank, rank_badge_url = await asyncio.to_thread(mossranking.scrape_profile, user_id)
            print(f"  -> {len(pbs)} categories found for user ID {user_id} ({username!r})")
            # A separate page (mosstotal.php) - don't let it failing (site
            # hiccup, layout change) sink the actual PB sync above, which is
            # the whole point of this handler; just omit the total points
            # display if it doesn't come through.
            total_points = None
            try:
                total_points = await asyncio.to_thread(mossranking.scrape_total_points, user_id)
            except Exception as e:
                print(f"  -> total points lookup failed (non-fatal): {e}")
            await websocket.send(json.dumps({
                "type": "MossRankingSynced", "ok": True, "userId": user_id,
                "username": username, "pbs": pbs, "rank": rank,
                "rankBadgeUrl": rank_badge_url,
                "totalPoints": total_points["points"] if total_points else None,
                "totalPointsRank": total_points["rank"] if total_points else None,
                "aboveName": total_points["aboveName"] if total_points else None,
                "abovePoints": total_points["abovePoints"] if total_points else None,
            }))
        except Exception as e:
            print(f"  -> sync failed: {e}")
            await websocket.send(json.dumps({
                "type": "MossRankingSynced", "ok": False, "error": str(e),
            }))

    elif msg_type == "RefreshMossTotal":
        # Lightweight sibling of SyncMossRanking - skips resolve_user_id
        # and scrape_profile (a full PB re-scrape) since the caller
        # already has a numeric user_id from a previous full sync, and
        # only needs a fresher rank/abovePoints snapshot. Fired
        # alongside ProjectPbRank on real PBs (see index.html's
        # maybeRecordSessionPb) so overall-rank standings - which drift
        # as OTHER players earn points too, unlike the fixed badge-point
        # thresholds - don't go stale between manual Syncs.
        user_id = msg.get("userId")
        print(f"Refreshing Moss total points for user ID {user_id!r}...")
        try:
            if not user_id:
                raise ValueError("No user ID known for this profile yet.")
            total_points = await asyncio.to_thread(mossranking.scrape_total_points, user_id)
            if not total_points:
                raise ValueError("Total points lookup returned nothing.")
            print(f"  -> rank {total_points['rank']}, {total_points['points']} points")
            await websocket.send(json.dumps({
                "type": "MossTotalRefreshed", "ok": True,
                "rank": total_points["rank"],
                "totalPoints": total_points["points"],
                "aboveName": total_points["aboveName"],
                "abovePoints": total_points["abovePoints"],
            }))
        except Exception as e:
            print(f"  -> refresh failed: {e}")
            await websocket.send(json.dumps({
                "type": "MossTotalRefreshed", "ok": False, "error": str(e),
            }))

    elif msg_type == "RefreshWorldRecords":
        print("Refreshing World Records from Moss Ranking...")
        try:
            result = await refresh_world_records()
            changes = result["changes"]
            wr_splits_added = "wrSplits" in result
            print(f"  -> refreshed, {len(changes)} change(s), {'some' if wr_splits_added else 'no'} split(s) backfilled")
            await broadcast(json.dumps({"type": "WorldRecordsRefreshed", **result}), "world_records")
        except Exception as e:
            print(f"  -> refresh failed: {e}")
            await websocket.send(json.dumps({
                "type": "WorldRecordsRefreshed", "ok": False, "error": str(e),
            }))

    elif msg_type == "ProjectPbRank":
        # Where a PB just saved through the Session PBs popup would
        # currently place, computed directly from the category's own
        # full leaderboard instead of waiting on a manual MossRanking
        # upload + SyncMossRanking round trip (which the player has to
        # do by hand, outside this app, so it's never immediate). Rating
        # is just time-vs-WR, same formula the site itself uses (see
        # scrape_category_leaderboard's own docstring for the live
        # verification this matched MossRanking's own displayed rank
        # exactly); rank is 1 + however many entries beat the new time.
        data = msg.get("data", {})
        category = data.get("category")
        time_str = data.get("time")
        print(f"Projecting rank/rating for {category!r} at {time_str!r}...")
        try:
            wr_entry = flatten_world_records(read_world_records_groups()).get(category)
            slug = wr_entry.get("slug") if wr_entry else None
            if not slug:
                raise ValueError(f"No MossRanking leaderboard known for {category!r}.")
            times = await asyncio.to_thread(mossranking.scrape_category_leaderboard, slug)
            new_seconds = mossranking.parse_time_to_seconds(time_str)
            wr_seconds = mossranking.parse_time_to_seconds(wr_entry["time"])
            rank = 1 + sum(1 for t in times if t < new_seconds)
            # Capped at 100% - the formula is "how you compare to the
            # WR", which only makes sense while the WR is still someone
            # ELSE's time to compare against. A new_seconds that beats
            # wr_seconds (a new world record) would otherwise push this
            # over 100%, which isn't a real rating MossRanking itself
            # would ever show - 100% (rank 1, by the same beaten-WR
            # logic) is the correct ceiling.
            rating_pct = min(100.0, (wr_seconds / new_seconds) * 100)
            rating = f"{rating_pct:.2f}%"
            print(f"  -> rank {rank}, rating {rating}")
            await websocket.send(json.dumps({
                "type": "PbRankProjected", "ok": True, "category": category,
                "time": time_str, "rank": rank, "rating": rating,
            }))
        except Exception as e:
            print(f"  -> projection failed: {e}")
            await websocket.send(json.dumps({
                "type": "PbRankProjected", "ok": False, "category": category, "error": str(e),
            }))

    elif msg_type == "MossMilestone":
        # index.html does all the actual detection/math (new-PB point
        # delta, passed-a-player, rank-tier change - see its own
        # checkMossMilestones-equivalent code) and just hands the result
        # here. The server assigns it an id and holds onto it (see
        # moss_milestone_queue above) until moss_milestone.html reports it
        # done, so index.html's queue panel can show it immediately - even
        # before the player switches to that overlay's own OBS scene -
        # instead of waiting on that page to exist at all.
        global moss_milestone_id_counter
        moss_milestone_id_counter += 1
        item = {"id": moss_milestone_id_counter, "data": msg.get("data", {})}
        moss_milestone_queue.append(item)
        await broadcast(json.dumps({"type": "MossMilestone", "data": item["data"], "id": item["id"]}), "moss_milestone")
        await broadcast(json.dumps({"type": "MossMilestoneQueueState", "data": {"queued": moss_milestone_queue}}), "moss_milestone_queue")

    elif msg_type == "MossMilestoneItemDone":
        # moss_milestone.html reports this once a sequence it was playing
        # has actually finished (see its playNextMossMilestone) - the only
        # way the server finds out a queued item is done and can drop it
        # from moss_milestone_queue above.
        item_id = (msg.get("data") or {}).get("id")
        moss_milestone_queue[:] = [it for it in moss_milestone_queue if it["id"] != item_id]
        await broadcast(json.dumps({"type": "MossMilestoneQueueState", "data": {"queued": moss_milestone_queue}}), "moss_milestone_queue")

    elif msg_type == "MossMilestoneQueueState":
        # moss_milestone.html's own live {playing, queued} report (its own
        # local queue, not this module's moss_milestone_queue) - richer
        # than this module's flat list since it actually knows which item
        # is mid-animation right now, so it's relayed through as-is and
        # overrides the flatter view above for as long as that page stays
        # connected.
        await broadcast(json.dumps({"type": "MossMilestoneQueueState", "data": msg.get("data", {})}), "moss_milestone_queue")

    elif msg_type == "DismissMossMilestoneQueueItem":
        # Drop it from this module's own list too, not just relay - so a
        # dismiss takes effect immediately even before moss_milestone.html
        # is connected, instead of waiting on that page's next report.
        item_id = (msg.get("data") or {}).get("id")
        moss_milestone_queue[:] = [it for it in moss_milestone_queue if it["id"] != item_id]
        await broadcast(json.dumps({"type": "MossMilestoneQueueState", "data": {"queued": moss_milestone_queue}}), "moss_milestone_queue")
        # Still relayed (not cached - same as before) so moss_milestone.html,
        # if it already pulled this item into its own local queue, drops it
        # there too; a no-op there if the item is the one currently playing.
        await broadcast(json.dumps({"type": "DismissMossMilestoneQueueItem", "data": msg.get("data", {})}), "dismiss_queue_item")

    elif msg_type == "SetComboHotkeys":
        action_id = msg.get("action")
        key_string = (msg.get("key") or "").strip()
        if action_id not in COMBO_ACTION_TARGETS and action_id not in COMBO_RESET_TARGETS:
            return
        global combo_hotkeys
        if key_string:
            combo_hotkeys[action_id] = key_string
        else:
            combo_hotkeys.pop(action_id, None)  # empty key = clear the binding
        try:
            COMBO_HOTKEYS_PATH.write_text(json.dumps(combo_hotkeys, indent=2))
        except Exception as e:
            print(f"Failed to save combo hotkeys: {e}")
        _apply_combo_hotkeys(asyncio.get_running_loop())
        print(f"Shop Counter hotkey {action_id} -> {key_string or '(cleared)'}")
        update_msg = json.dumps({"type": "ComboHotkeys", "data": combo_hotkeys})
        if clients:
            await asyncio.gather(
                *(client.send(update_msg) for client in clients), return_exceptions=True
            )

    elif msg_type == "SetComboOverlaySettings":
        data = msg.get("data", {})
        global combo_overlay_settings
        combo_overlay_settings.update({
            k: _coerce_combo_overlay_setting(k, v) for k, v in data.items()
            if k in COMBO_OVERLAY_SETTINGS_DEFAULTS
        })
        try:
            COMBO_OVERLAY_SETTINGS_PATH.write_text(json.dumps(combo_overlay_settings, indent=2))
        except Exception as e:
            print(f"Failed to save combo overlay settings: {e}")
        print(f"Shop Counter overlay settings -> {combo_overlay_settings}")
        update_msg = json.dumps({"type": "ComboOverlaySettings", "data": combo_overlay_settings})
        if clients:
            await asyncio.gather(
                *(client.send(update_msg) for client in clients), return_exceptions=True
            )

    elif msg_type == "CheckForUpdate":
        try:
            tag_name, html_url, asset_url = await asyncio.to_thread(_fetch_latest_release)
            latest_version = tag_name.lstrip("vV")
            available = _parse_version(latest_version) > _parse_version(VERSION)
            print(f"Update check: current={VERSION} latest={latest_version} available={available}")
            await websocket.send(json.dumps({
                "type": "UpdateCheckResult", "ok": True,
                "currentVersion": VERSION, "latestVersion": latest_version,
                "available": available, "releaseUrl": html_url, "assetUrl": asset_url,
            }))
        except Exception as e:
            print(f"Update check failed: {e}")
            await websocket.send(json.dumps({
                "type": "UpdateCheckResult", "ok": False, "error": str(e), "currentVersion": VERSION,
            }))

    elif msg_type == "ApplyUpdate":
        asset_url = msg.get("assetUrl")
        if not getattr(sys, "frozen", False):
            await websocket.send(json.dumps({
                "type": "UpdateApplyResult", "ok": False,
                "error": "Self-update only works in the packaged .exe, not when running from source.",
            }))
            return
        if not asset_url:
            await websocket.send(json.dumps({
                "type": "UpdateApplyResult", "ok": False, "error": "No download URL given.",
            }))
            return
        try:
            # Same refresh the "Refresh World Records" button triggers -
            # run here too so the override/cache files next to the exe
            # (which survive the swap below untouched) are already current
            # by the time the updated exe starts, instead of leaving
            # whatever was last cached to silently shadow fresh data again.
            # Best-effort: a refresh failure (offline, MossRanking down)
            # shouldn't block installing the update itself.
            try:
                await refresh_world_records()
                print("  -> World Records refreshed as part of the update")
            except Exception as e:
                print(f"  -> World Records refresh skipped (update continues): {e}")

            print(f"Downloading update from {asset_url} ...")
            await asyncio.to_thread(_download_and_apply_update, asset_url)
            # The helper script is now waiting for this exact process to
            # exit before it can swap the exe file - tell the page the
            # update is on its way, then exit so that can happen.
            await websocket.send(json.dumps({"type": "UpdateApplyResult", "ok": True}))
            await asyncio.sleep(0.5)  # give the send above a moment to actually flush
            os._exit(0)
        except Exception as e:
            print(f"Update apply failed: {e}")
            await websocket.send(json.dumps({
                "type": "UpdateApplyResult", "ok": False, "error": str(e),
            }))


async def ws_handler(websocket):
    if websocket.request.path != WS_PATH:
        return
    clients.add(websocket)
    print(f"PB tracker page connected ({len(clients)} connected)")
    try:
        if latest_category_message is not None:
            await websocket.send(latest_category_message)
        if latest_session_message is not None:
            await websocket.send(latest_session_message)
        # Replay the whole backlog (not just the latest one) as individual
        # "MossMilestone" sends, in order - lets a freshly-(re)loaded
        # moss_milestone.html (switching to that scene reloads the page,
        # since it's its own OBS source with "Shutdown source when not
        # visible" on) pick up everything that queued up while it wasn't
        # loaded and play through all of it, same as it already does for
        # several landing while it's already connected. A connecting
        # dashboard tab just ignores these (it only acts on
        # "MossMilestoneQueueState" below).
        for item in moss_milestone_queue:
            await websocket.send(json.dumps({"type": "MossMilestone", "data": item["data"], "id": item["id"]}))
        await websocket.send(json.dumps({"type": "MossMilestoneQueueState", "data": {"queued": moss_milestone_queue}}))
        # Current live state (not a "last broadcast message" replay like
        # the two above - combo_hotkeys is just read directly) so a
        # freshly opened dashboard tab renders the real bindings right away.
        await websocket.send(json.dumps({"type": "ComboHotkeys", "data": combo_hotkeys}))
        await websocket.send(json.dumps({"type": "ComboOverlaySettings", "data": combo_overlay_settings}))
        async for message in websocket:
            await handle_client_message(websocket, message)
    finally:
        clients.discard(websocket)
        print(f"PB tracker page disconnected ({len(clients)} connected)")


async def broadcast(message, which):
    global latest_category_message, latest_session_message
    if which == "category":
        latest_category_message = message
    elif which == "session":
        latest_session_message = message
    # else (any other label, e.g. "combo_bump"/"world_records"/
    # "moss_milestone"/"moss_milestone_queue"/"dismiss_queue_item"): a
    # one-shot action or something replayed straight from
    # moss_milestone_queue instead (see ws_handler) - deliberately not
    # cached as a single "latest message" here, unlike the branches above.
    if clients:
        await asyncio.gather(
            *(client.send(message) for client in clients), return_exceptions=True
        )


async def upstream_loop(url, which, label):
    """Relays an HD Toolbox feed (just category now - see module docstring
    for why session/per-area splits reads the game's own live state
    directly instead) to every connected pb_tracker client - see
    broadcast() and ws_handler(). Retries every 2s while HD Toolbox isn't
    open."""
    announced_waiting = False
    while True:
        try:
            async with websockets.connect(url, origin=HD_TOOLBOX_ORIGIN) as ws:
                print(f"Connected to HD Toolbox {label}")
                announced_waiting = False
                async for message in ws:
                    await broadcast(message, which)
        except Exception:
            # Print this once, not on every retry - HD Toolbox may just not
            # be open yet, which is normal at launch, not an error to spam.
            if not announced_waiting:
                print(f"Waiting for {label} (HD Toolbox) to open...")
                announced_waiting = True
        await asyncio.sleep(2)


async def session_poll_loop():
    """Local replacement for HD Toolbox's own Run Tracker feed (see
    game_reader.py and the module docstring above) - pymem's underlying
    Win32 calls are blocking, so the actual polling runs on its own OS
    thread rather than sharing this coroutine's event loop, and hands
    each update back to it thread-safely via run_coroutine_threadsafe.
    A no-op (just parks forever) if game_reader failed to import."""
    if game_reader is None:
        return

    loop = asyncio.get_running_loop()
    stop_event = threading.Event()

    def on_update(run_state):
        message = json.dumps({"type": "Session", "data": {"data": {"run_state": run_state}}})
        asyncio.run_coroutine_threadsafe(broadcast(message, "session"), loop)

    announced = {"status": None}

    def on_status(status):
        # Mirrors upstream_loop's own "don't spam the log" shape above -
        # only prints on an actual transition, not every poll.
        if status != announced["status"]:
            print(f"Run tracker (reading Spelunky.exe's live game state): {status}")
            announced["status"] = status

    threading.Thread(
        target=game_reader.poll_loop, args=(on_update, on_status, stop_event), daemon=True
    ).start()

    # Never returns in normal operation - the thread above does the actual
    # work and reports back via on_update/broadcast; this coroutine just
    # needs to stay alive alongside it for asyncio.gather in main().
    while True:
        await asyncio.sleep(3600)


async def hd_toolbox_runs_loop():
    """Relays HD Toolbox's own /ws/session "runs" counter (whatever its
    own Session panel shows) under its own message type - so
    combo_tally.html's own board (RUN#/WINS/combo tallies) can tell when
    THAT counter drops (the player reset their session in HD Toolbox
    itself) and reset itself to match, instead of silently drifting out
    of sync forever (request: "why isnt my shoptracker resetting... even
    i[f] my session tracker reads 0 runs"). See combo_tally.html's own
    handleHdToolboxRuns for the actual reset logic - this just forwards
    the number."""
    announced_waiting = False
    while True:
        try:
            async with websockets.connect(HD_TOOLBOX_SESSION_WS, origin=HD_TOOLBOX_ORIGIN) as ws:
                print("Connected to HD Toolbox session runs feed")
                announced_waiting = False
                async for message in ws:
                    try:
                        runs = json.loads(message)["data"]["data"]["runs"]
                    except Exception:
                        continue
                    await broadcast(
                        json.dumps({"type": "HdToolboxSessionRuns", "data": {"runs": runs}}),
                        "hd_toolbox_session_runs",
                    )
        except Exception:
            if not announced_waiting:
                print("Waiting for HD Toolbox (session runs feed) to open...")
                announced_waiting = True
        await asyncio.sleep(2)


async def main(started_event):
    async with serve(ws_handler, HOST, PORT, process_request=process_request):
        # Binding succeeded - safe to let the main thread's startup wait
        # continue now, before the (never-returning) relay loop below.
        started_event.set()
        url = f"http://{HOST}:{PORT}"
        print(f"PB tracker running at {url}")
        print("Opening it in your browser now. Leave this window open while you play.")
        print("(Add it as an OBS Browser Source using the URL above plus ?transparent)")
        try:
            webbrowser.open(url)
        except Exception:
            pass  # not fatal - they can still open the URL themselves
        _apply_combo_hotkeys(asyncio.get_running_loop())
        await asyncio.gather(
            upstream_loop(HD_TOOLBOX_WS, "category", "category tracker"),
            session_poll_loop(),
            hd_toolbox_runs_loop(),
        )


def run_server_thread(started_event, error_holder):
    """Runs the asyncio server on a background thread so the main thread is
    free to run the tray icon's own event/message loop instead - Win32
    needs the main thread for that on Windows."""
    try:
        asyncio.run(main(started_event))
    except OSError as e:
        error_holder["kind"] = "os"
        error_holder["error"] = e
        started_event.set()
    except Exception as e:
        error_holder["kind"] = "other"
        error_holder["error"] = e
        started_event.set()


def request_quit():
    """Hard-exits the whole process - called from tray_icon's own
    on_exit (tray Quit, the taskbar window's "Close window", or Alt+F4
    while it's focused) and from the watcher thread below when a second
    launch of the exe signals this one to quit instead of erroring out
    on the port already being in use. os._exit (not sys.exit) because
    the server thread is a daemon with no clean-shutdown hook wired up
    (just an infinite relay loop), and because this needs to work
    unconditionally regardless of which thread calls it."""
    os._exit(0)


def open_dashboard():
    try:
        webbrowser.open(f"http://{HOST}:{PORT}")
    except Exception:
        pass


if __name__ == "__main__":
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW(None, False, MUTEX_NAME)
    if k32.GetLastError() == ERROR_ALREADY_EXISTS:
        # Already running - signal it to quit (same as its own tray
        # icon's Quit) and exit immediately, instead of going on to bind
        # the port a second time and hitting "address already in use".
        quit_event = k32.OpenEventW(0x2, False, QUIT_EVENT_NAME)  # EVENT_MODIFY_STATE
        if quit_event:
            k32.SetEvent(quit_event)
            k32.CloseHandle(quit_event)
        sys.exit(0)

    quit_event = k32.CreateEventW(None, True, False, QUIT_EVENT_NAME)

    def _watch_quit_event():
        k32.WaitForSingleObject(quit_event, 0xFFFFFFFF)
        request_quit()

    threading.Thread(target=_watch_quit_event, daemon=True).start()

    started_event = threading.Event()
    error_holder = {}
    server_thread = threading.Thread(
        target=run_server_thread, args=(started_event, error_holder), daemon=True
    )
    server_thread.start()
    started_event.wait()

    if error_holder:
        e = error_holder["error"]
        # No console to print a lingering error into anymore - show a
        # native message box instead, so a double-clicked .exe that fails
        # to start still tells the user why instead of just vanishing.
        if error_holder["kind"] == "os":
            msg = f"Couldn't start: {e}"
            if e.errno in (10048, 98) or "already in use" in str(e).lower() or "usage" in str(e).lower():
                msg += (
                    f"\n\nSomething is already using port {PORT} - is the PB tracker "
                    "already running (check for another window, or a tray icon)?"
                )
        else:
            msg = f"Unexpected error: {e}"
        print(msg)  # still goes to server.log
        try:
            MB_ICONERROR = 0x10
            ctypes.windll.user32.MessageBoxW(None, msg, "PB Tracker", MB_ICONERROR)
        except Exception:
            pass
    else:
        try:
            tray_icon.run(
                str(BUNDLE_DIR / "frog.ico"),
                "PB Tracker - running",
                "PB Tracker",
                open_dashboard,
                request_quit,
            )
        except KeyboardInterrupt:
            pass
