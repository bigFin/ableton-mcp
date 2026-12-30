"""Host-side installation, diagnostics, and launching for Ableton Live."""

import csv
import json
import os
import re
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from collections import deque
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from time import monotonic, sleep

from remote_script.Ableton_MCP.wire import read_frame, write_frame

SCRIPT_NAME = "Ableton_MCP"
SCRIPT_PATH = Path(__file__).resolve().parents[1] / "remote_script" / SCRIPT_NAME
MARKER = b"MidiRemoteScriptPreferences"
SLOT_COUNT = 7


def open_set(path, *, launcher=None, runner=None):
    """Launch a Set without the bridge. Tests can override the Linux launcher or process runner."""
    file = Path(path).expanduser()
    if file.suffix.lower() != ".als":
        raise ValueError("path must end in .als")
    resolved = file.resolve()
    if resolved.suffix.lower() != ".als" or not resolved.is_file():
        raise ValueError(f"path must resolve to an existing .als file: {file}")
    target = str(resolved)
    if os.name == "nt":
        (os.startfile if runner is None else runner)(target)
        executable = "os.startfile"
    else:
        if sys.platform == "darwin":
            command = ["open", "-a", "Ableton Live 12 Suite", target]
        elif sys.platform == "linux":
            executable = shutil.which("ableton-live") if launcher is None else str(launcher)
            if not executable:
                raise RuntimeError("Cannot find ableton-live on PATH")
            command = [executable, target]
        else:
            raise RuntimeError(f"Opening Live Sets is not supported on {sys.platform}")
        executable = command[0]
        (subprocess.Popen if runner is None else runner)(
            command, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    return {"launched": True, "path": target, "launcher": executable}


def open_live(path=None, *, wait_for_bridge=False, timeout_seconds=45, port=None,
              launcher=None, runner=None, ping_fn=None):
    """Launch Ableton Live (optionally with a .als path) and optionally wait for the MCP bridge."""
    if type(wait_for_bridge) is not bool:
        raise ValueError("wait_for_bridge must be a boolean")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 1 <= timeout_seconds <= 120:
        raise ValueError("timeout_seconds must be a number between 1 and 120")

    if path is not None:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        result = open_set(path, launcher=launcher, runner=runner)
    else:
        if sys.platform == "darwin":
            command = ["open", "-a", "Ableton Live 12 Suite"]
        elif sys.platform == "linux":
            executable = shutil.which("ableton-live") if launcher is None else str(launcher)
            if not executable:
                raise RuntimeError("Cannot find ableton-live on PATH")
            command = [executable]
        elif os.name == "nt":
            program_data = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
            exes = sorted(program_data.glob("Ableton/Live */Program/Ableton Live *.exe"), reverse=True)
            if not exes:
                raise RuntimeError("Could not locate Ableton Live executable under ProgramData")
            command = [str(exes[0])]
        else:
            raise RuntimeError(f"Launching Ableton Live is not supported on {sys.platform}")
        (subprocess.Popen if runner is None else runner)(
            command, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        result = {"launched": True, "path": None, "launcher": command[0]}

    if wait_for_bridge:
        check = _bridge_ping if ping_fn is None else ping_fn
        bridge_port = os.environ.get("ABLETON_MCP_PORT", "3360") if port is None else port
        deadline = monotonic() + float(timeout_seconds)
        bridge = check(bridge_port)
        while not bridge.get("ok") and monotonic() < deadline:
            sleep(min(0.5, max(0.05, deadline - monotonic())))
            bridge = check(bridge_port)
        result["bridge_ready"] = bool(bridge.get("ok"))
        result["bridge"] = bridge
    return result


def _dispatch_graceful_close():
    """Ask the host window manager or OS to gracefully close Ableton Live (WM_CLOSE / quit)."""
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["osascript", "-e", 'tell application "Ableton Live 12 Suite" to quit'],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if proc.returncode == 0:
            return {"dispatched": True, "method": "osascript"}
        return {"dispatched": False, "method": "osascript", "error": proc.stderr.strip() or "osascript failed"}

    if os.name == "nt":
        proc = subprocess.run(
            ["taskkill", "/IM", "Ableton Live*.exe"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if proc.returncode == 0:
            return {"dispatched": True, "method": "taskkill"}
        return {"dispatched": False, "method": "taskkill", "error": proc.stderr.strip() or "taskkill failed"}

    if sys.platform.startswith("linux"):
        niri = shutil.which("niri")
        if niri:
            probe = subprocess.run([niri, "msg", "-j", "windows"], capture_output=True, text=True, timeout=5, check=False)
            if probe.returncode == 0:
                try:
                    windows = json.loads(probe.stdout)
                except ValueError:
                    windows = []
                live_wins = [w for w in windows if "Ableton Live" in (w.get("title") or "")]
                if live_wins:
                    for win in live_wins:
                        subprocess.run([niri, "msg", "action", "close-window", "--id", str(win["id"])],
                                       capture_output=True, text=True, timeout=5, check=False)
                    return {"dispatched": True, "method": "niri", "window_ids": [w["id"] for w in live_wins]}
        xdotool = shutil.which("xdotool")
        if xdotool:
            probe = subprocess.run([xdotool, "search", "--name", "Ableton Live"],
                                   capture_output=True, text=True, timeout=5, check=False)
            wids = [line.strip() for line in probe.stdout.splitlines() if line.strip()]
            if wids:
                for wid in wids:
                    subprocess.run([xdotool, "windowclose", wid], capture_output=True, text=True, timeout=5, check=False)
                return {"dispatched": True, "method": "xdotool", "window_ids": wids}
        wmctrl = shutil.which("wmctrl")
        if wmctrl:
            proc = subprocess.run([wmctrl, "-c", "Ableton Live"], capture_output=True, text=True, timeout=5, check=False)
            if proc.returncode == 0:
                return {"dispatched": True, "method": "wmctrl"}
    return {"dispatched": False, "method": None, "error": "No supported graceful window-close mechanism found"}


def close_live(*, save_first=False, force=False, wait_seconds=15, expected_set=None, als_path=None,
               set_generation=None, save_fn=None, status_fn=None, running_fn=None, close_fn=None):
    """Gracefully close Ableton Live after verifying there are no unsaved changes or blocking dialogs."""
    if type(save_first) is not bool:
        raise ValueError("save_first must be a boolean")
    if type(force) is not bool:
        raise ValueError("force must be a boolean")
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, int) or not 1 <= wait_seconds <= 60:
        raise ValueError("wait_seconds must be an integer between 1 and 60")

    check_running = is_live_running if running_fn is None else running_fn
    if check_running() is False:
        return {"ok": True, "outcome": "already_closed", "live_running": False}

    save_result = None
    if save_first:
        if save_fn is None:
            raise RuntimeError("save_first requires a save handler")
        save_result = save_fn(expected_set=expected_set, als_path=als_path, set_generation=set_generation)
        if not save_result.get("ok"):
            return {"ok": False, "outcome": "save_failed", "save": save_result, "live_running": True}

    if not force and status_fn is not None:
        try:
            status = status_fn()
        except Exception:
            status = None
        if isinstance(status, dict) and status.get("ok"):
            if status.get("dirty"):
                return {"ok": False, "outcome": "dirty_unsaved", "set_name": status.get("set_name"),
                        "title": status.get("title"), "live_running": True}
            if status.get("popup_blocking") or status.get("modal_dialogs") or status.get("enabled") is False:
                return {"ok": False, "outcome": "blocked_by_dialog",
                        "modal_dialogs": status.get("modal_dialogs", []), "live_running": True}

    dispatch = (_dispatch_graceful_close if close_fn is None else close_fn)()
    if not dispatch.get("dispatched"):
        return {"ok": False, "outcome": "close_dispatch_failed", **dispatch, "live_running": True}

    deadline = monotonic() + wait_seconds
    still_running = check_running()
    while still_running is not False and monotonic() < deadline:
        sleep(min(0.25, max(0.05, deadline - monotonic())))
        still_running = check_running()

    result = {
        "ok": still_running is False,
        "outcome": "closed" if still_running is False else "timeout_still_running",
        "live_running": bool(still_running),
        "method": dispatch.get("method"),
    }
    if save_result is not None:
        result["save"] = save_result
    return result


def find_default_template(wine_prefix=None):
    override = os.environ.get("ABLETON_TEMPLATE_ALS")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file() and candidate.suffix.lower() == ".als":
            return candidate
        raise ValueError(f"ABLETON_TEMPLATE_ALS must point to an existing .als file: {candidate}")
    candidates = []
    if sys.platform == "linux":
        prefix = Path(wine_prefix or os.environ.get("WINEPREFIX") or Path.home() / ".wine-ableton").expanduser()
        # Prefer the user's saved DefaultLiveSet.als (written by their installed
        # Live version) before falling back to ProgramData's older built-in file,
        # which can trigger an older-version Save modal on first Ctrl+S.
        candidates.extend(sorted(prefix.glob(
            "drive_c/users/*/Documents/Ableton/User Library/Templates/DefaultLiveSet.als"
        ), reverse=True))
        candidates.extend(sorted(prefix.glob(
            "drive_c/ProgramData/Ableton/Live */Resources/Builtin/Templates/DefaultLiveSet.als"
        ), reverse=True))
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Music/Ableton/User Library/Templates/DefaultLiveSet.als")
        candidates.extend(sorted(Path("/Applications").glob(
            "Ableton Live *.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als"
        ), reverse=True))
    elif os.name == "nt":
        candidates.append(Path.home() / "Documents/Ableton/User Library/Templates/DefaultLiveSet.als")
        program_data = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
        candidates.extend(sorted(program_data.glob(
            "Ableton/Live */Resources/Builtin/Templates/DefaultLiveSet.als"
        ), reverse=True))
    for path in candidates:
        if path.is_file():
            return path
    raise RuntimeError("Could not locate DefaultLiveSet.als; pass template_path or set ABLETON_TEMPLATE_ALS")


def _seed_project_info(parent):
    project_info = parent / "Ableton Project Info"
    try:
        project_info.mkdir()
    except FileExistsError:
        if not project_info.is_dir():
            raise
        return

    # The only metadata file in fresh Live 12 projects is AProject.ico.
    # Generate a standalone 1x1 transparent ICO rather than copying user files.
    bitmap = struct.pack("<IIIHHIIIIII", 40, 1, 2, 1, 32, 0, 0, 0, 0, 0, 0)
    bitmap += b"\0\0\0\0\x80\0\0\0"  # BGRA pixel and padded AND mask.
    icon = struct.pack("<HHHBBBBHHII", 0, 1, 1, 1, 1, 0, 0, 1, 32, len(bitmap), 22) + bitmap
    (project_info / "AProject.ico").write_bytes(icon)


def create_set(path, *, template_path=None, open_in_live=True, wine_prefix=None, launcher=None, runner=None):
    """Create a named Set from a clean template in a project folder, optionally opening it in Live."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    if not isinstance(open_in_live, bool):
        raise ValueError("open_in_live must be a boolean")
    target = Path(path).expanduser()
    if target.suffix.lower() != ".als":
        raise ValueError("path must end in .als")
    resolved = target.resolve()
    if resolved.suffix.lower() != ".als":
        raise ValueError("path must resolve to a .als file")
    if resolved.exists():
        raise ValueError(f"Refusing to overwrite existing path: {resolved}")

    if template_path is not None:
        if not isinstance(template_path, str) or not template_path.strip():
            raise ValueError("template_path must be a non-empty string")
        template = Path(template_path).expanduser().resolve()
        if template.suffix.lower() != ".als" or not template.is_file():
            raise ValueError(f"template_path must resolve to an existing .als file: {template_path}")
    else:
        template = find_default_template(wine_prefix=wine_prefix).resolve()

    resolved.parent.mkdir(parents=True, exist_ok=True)
    _seed_project_info(resolved.parent)
    shutil.copy2(template, resolved)
    result = {"created": True, "path": str(resolved), "template": str(template), "launched": False}
    if open_in_live:
        launched = open_set(str(resolved), launcher=launcher, runner=runner)
        result["launched"] = launched["launched"]
        result["launcher"] = launched["launcher"]
    return result


def _parse_tail(data):
    """Return (start offset, slots), rejecting missing or ambiguous layouts."""
    marker = data.find(MARKER)
    if marker < 0:
        raise ValueError("Missing MidiRemoteScriptPreferences schema marker")
    end = len(data) - 4  # The TakeOverModeEnum is not part of the slots.
    # A length prefix isn't discoverable by splitting on NULs. Walk backward,
    # accepting a string only when it joins a validated suffix at the exact offset.
    strings = {end: (0, end, None)}
    starts = []
    expected = SLOT_COUNT * 3
    for pos in range(end - 6, marker + len(MARKER) - 1, -2):
        count, = struct.unpack_from("<I", data, pos)
        stop = pos + 4 + 2 * count
        if not count or stop not in strings or strings[stop][0] == expected:
            continue
        try:
            value = data[pos + 4:stop].decode("utf-16le")
        except UnicodeDecodeError:
            continue
        if not value.isprintable():
            continue
        length = strings[stop][0] + 1
        strings[pos] = (length, stop, value)
        if length == expected:
            starts.append(pos)
    if len(starts) != 1:
        raise ValueError("Expected one unambiguous tail of 7 Control Surface slots before the final 4 bytes")
    pos = start = starts[0]
    values = []
    while pos != end:
        _, pos, value = strings[pos]
        values.append(value)
    return start, [tuple(values[i:i + 3]) for i in range(0, expected, 3)]


def parse_control_surface_slots(data):
    """Parse the seven (script_name, input_port, output_port) tuples from bytes."""
    return _parse_tail(data)[1]


def _encode_name(value):
    encoded = value.encode("utf-16le")
    return struct.pack("<I", len(encoded) // 2) + encoded


def _check_slot(slot):
    if slot is not None and (type(slot) is not int or not 0 <= slot < SLOT_COUNT):
        raise ValueError("slot must be an integer from 0 to 6")


def enable_control_surface(cfg_path, script_name=SCRIPT_NAME, slot=None, dry_run=False):
    """Update one slot, return its status, and leave a backup before replacing the file."""
    _check_slot(slot)
    if not script_name or not script_name.isprintable() or script_name == "None":
        raise ValueError("script_name must be a printable Control Surface name other than None")
    path = Path(cfg_path).expanduser().resolve(strict=True)
    data = path.read_bytes()
    start, slots = _parse_tail(data)
    for index, (name, _, _) in enumerate(slots):
        if name == script_name:
            return {"status": "already_enabled", "slot": index, "backup": None}
    if slot is None:
        slot = next((index for index, (name, _, _) in enumerate(slots) if name == "None"), None)
        if slot is None:
            raise ValueError("No free Control Surface slot; select one explicitly with --slot N (0–6)")
    if dry_run:
        return {"status": "would_enable", "slot": slot, "backup": None}

    offset = start + sum(len(_encode_name(value)) for row in slots[:slot] for value in row)
    end = offset + sum(len(_encode_name(value)) for value in slots[slot])
    updated = data[:offset] + b"".join(map(_encode_name, (script_name, "None", "None"))) + data[end:]
    backup = _replace_preferences_file(path, data, updated)
    return {"status": "enabled", "slot": slot, "backup": backup}


def _read_optional_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _replace_preferences_file(path, data, updated):
    """Stage and sync the replacement, backing up existing bytes before the swap."""
    backup = None
    with tempfile.TemporaryDirectory(prefix=f".{path.name}.", dir=path.parent) as folder:
        tmp = Path(folder) / path.name
        with tmp.open("wb") as stream:
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
        if data is not None:
            mode = stat.S_IMODE(path.stat().st_mode)
            tmp.chmod(mode)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = path.with_name(f"{path.name}.{timestamp}.bak")
            # Keep the original untouched if creating the backup fails, and
            # never overwrite a previous backup.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(backup, flags, mode), "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        note = f" (backup: {backup})" if backup is not None else ""
        if _read_optional_bytes(path) != data:
            raise ValueError(f"{path.name} changed during setup; not replacing it{note}")
        try:
            os.replace(tmp, path)
        except OSError as exc:
            recovery = f"; the backup is at {backup}" if backup is not None else ""
            raise OSError(f"Could not replace {path}{recovery}: {exc}") from exc
    return str(backup) if backup is not None else None


def _newest(paths):
    dated = []
    for path in paths:
        try:
            if path.is_file():
                dated.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    return max(dated)[1] if dated else None


def discover_paths(*, cfg_path=None, log_path=None, remote_scripts_dirs=None, wine_prefix=None):
    """Prefer explicit overrides, then Wine, then the native Live locations."""
    home = Path.home()
    prefix = Path(wine_prefix or os.environ.get("WINEPREFIX") or home / ".wine-ableton").expanduser()
    drive = prefix / "drive_c"
    wine_scripts = sorted(p / "MIDI Remote Scripts" for p in (drive / "ProgramData/Ableton").glob("Live 12*/Resources"))
    wine_user_scripts = sorted(drive.glob("users/*/Documents/Ableton/User Library/Remote Scripts"))
    user_library_override = os.environ.get("ABLETON_USER_LIBRARY")
    if user_library_override:
        wine_user_scripts.append(Path(user_library_override).expanduser() / "Remote Scripts")
    wine_prefs = list(drive.glob("users/*/AppData/Roaming/Ableton/Live 12*/Preferences"))
    native_prefs = []
    native_scripts = []
    if sys.platform == "darwin":
        # Live's macOS preferences files are directly under Live <version>.
        native_prefs = list((home / "Library/Preferences/Ableton").glob("Live 12*"))
        native_scripts = [home / "Music/Ableton/User Library/Remote Scripts"]
        for apps in (Path("/Applications"), home / "Applications"):
            native_scripts += sorted(apps.glob("Ableton Live 12*.app/Contents/App-Resources/MIDI Remote Scripts"))
    elif sys.platform == "win32":
        roaming = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
        programdata = Path(os.environ.get("PROGRAMDATA") or "C:/ProgramData")
        native_prefs = list((roaming / "Ableton").glob("Live 12*/Preferences"))
        native_scripts = [home / "Documents/Ableton/User Library/Remote Scripts"]
        native_scripts += sorted((programdata / "Ableton").glob("Live 12*/Resources/MIDI Remote Scripts"))

    cfg = cfg_path or os.environ.get("ABLETON_MCP_PREFERENCES")
    cfg = (Path(cfg).expanduser() if cfg else _newest(p / "Preferences.cfg" for p in wine_prefs)
           or _newest(p / "Preferences.cfg" for p in native_prefs))
    log = log_path or os.environ.get("ABLETON_MCP_LOG")
    if log:
        log = Path(log).expanduser()
    elif cfg is not None:
        sibling = cfg.with_name("Log.txt")
        log = sibling if sibling.is_file() else None
    else:
        log = _newest(p / "Log.txt" for p in wine_prefs) or _newest(p / "Log.txt" for p in native_prefs)

    if remote_scripts_dirs is None:
        override = os.environ.get("ABLETON_MCP_REMOTE_SCRIPTS")
        if override:
            remote_scripts_dirs = override.split(os.pathsep)
        else:
            wine_scripts += [p for p in wine_user_scripts if p.is_dir()]
            remote_scripts_dirs = [p for p in wine_scripts if p.is_dir() or p.parent.is_dir()] or [
                p for p in native_scripts if p.is_dir() or p.parent.is_dir()
            ]
    dirs = list(dict.fromkeys(Path(p).expanduser().absolute() for p in remote_scripts_dirs if p))
    return {"preferences_cfg": cfg, "log_txt": log, "remote_scripts_dirs": dirs, "script_source": SCRIPT_PATH}


def _options_path(preferences_dir, cfg_path, wine_prefix):
    if preferences_dir is not None:
        return Path(preferences_dir).expanduser() / "Options.txt"
    if cfg_path is None:
        cfg_path = discover_paths(wine_prefix=wine_prefix)["preferences_cfg"]
    return Path(cfg_path).expanduser().with_name("Options.txt") if cfg_path is not None else None


def _active_option(line):
    entry = line.strip()
    return entry if entry and not entry.startswith(("#", ";", "//")) else None


def _options_lines(data):
    # Keep the physical newlines and round-trip any undecodable bytes when editing.
    return list(StringIO((data or b"").decode("utf-8-sig", errors="surrogateescape"), newline=""))


def _options_report(path, data):
    lines = _options_lines(data)
    return {"path": str(path) if path is not None else None, "exists": data is not None,
            "entries": list(filter(None, map(_active_option, lines))),
            "raw_lines": [line.rstrip("\r\n") for line in lines]}


def read_options_txt(preferences_dir=None, *, cfg_path=None, wine_prefix=None):
    """Read Options.txt; raw lines keep whitespace and comments but omit line endings."""
    path = _options_path(preferences_dir, cfg_path, wine_prefix)
    return _options_report(path, _read_optional_bytes(path) if path is not None else None)


def _option_key(entry):
    return entry.partition("=")[0].rstrip()


def _option_requests(values):
    result = {}
    if values is None:
        return result
    if isinstance(values, str):
        values = (values,)
    for value in values:
        if not isinstance(value, str) or value.splitlines() != [value] or "\0" in value or "\ufeff" in value:
            raise ValueError("Options.txt requests must be single option lines")
        entry = _active_option(value)
        if entry is None or not _option_key(entry):
            raise ValueError("Options.txt requests must be non-empty options, not comments")
        result[_option_key(entry)] = entry
    return result


def configure_options_txt(add=None, remove=None, *, dry_run=False, preferences_dir=None, cfg_path=None,
                          wine_prefix=None):
    """Edit Options.txt by key, or preview the result without writing.

    Adds win over removes; replaced lines are reported as removed and added.
    An existing file is backed up; a newly created file has no backup.
    """
    additions, removals = _option_requests(add), _option_requests(remove)
    path = _options_path(preferences_dir, cfg_path, wine_prefix)
    if path is None and additions:
        raise ValueError("No Live Preferences directory found; pass preferences_dir or cfg_path")
    target = path.resolve() if path is not None else None
    data = _read_optional_bytes(target) if target is not None else None
    lines = _options_lines(data)
    kept, added, removed = [], [], []
    pending = additions.copy()
    for line in lines:
        entry = _active_option(line)
        key = _option_key(entry) if entry is not None else None
        if key in additions:
            replacement = pending.pop(key, None)
            if replacement == entry:
                kept.append(line)
                continue
            removed.append(entry)
            if replacement is not None:
                added.append(replacement)
                # Keep indentation and trailing whitespace at the edited line.
                start = len(line) - len(line.lstrip())
                kept.append(line[:start] + replacement + line[start + len(entry):])
        elif key in removals:
            removed.append(entry)
        else:
            kept.append(line)
    if pending:
        newline = next((line[len(line.rstrip("\r\n")):] for line in lines if line.endswith(("\r", "\n"))), "\n")
        if kept and not kept[-1].endswith(("\r", "\n")):
            kept[-1] += newline
        added.extend(pending.values())
        kept.extend(entry + newline for entry in pending.values())

    result = {"path": str(path) if path is not None else None, "status": "unchanged",
              "added": added, "removed": removed, "entries": list(filter(None, map(_active_option, kept))),
              "backup": None}
    if added or removed:
        if dry_run:
            result["status"] = "would_update"
        else:
            encoding = "utf-8-sig" if data and data.startswith(b"\xef\xbb\xbf") else "utf-8"
            updated = "".join(kept).encode(encoding, errors="surrogateescape")
            result["backup"] = _replace_preferences_file(target, data, updated)
            result["status"] = "updated"
    return result


def _live_executable(value):
    name = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return name == "ableton live" or name.startswith("ableton live ")


def is_live_running():
    """Return True/False when observable, None if process detection is unavailable."""
    try:
        if sys.platform.startswith("linux"):
            for proc in Path("/proc").iterdir():
                if not proc.name.isdecimal():
                    continue
                try:
                    argv0 = (proc / "cmdline").read_bytes().split(b"\0", 1)[0]
                    if _live_executable(os.fsdecode(argv0)) or _live_executable((proc / "comm").read_text().strip()):
                        return True
                except (OSError, UnicodeError):
                    continue
            return False
        if sys.platform == "darwin":
            output = subprocess.check_output(["ps", "-axo", "comm="], text=True, timeout=2)
            return any(_live_executable(line.strip()) or ("/Ableton Live" in line and line.endswith("/Contents/MacOS/Live"))
                       for line in output.splitlines())
        if sys.platform == "win32":
            output = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True, errors="replace", timeout=2)
            return any(row and _live_executable(row[0]) for row in csv.reader(output.splitlines()))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def _link_status(path, source):
    if path.is_symlink():
        target = path.readlink()
        try:
            matches = (path.parent / target).resolve() == source
        except RuntimeError:  # A symlink loop is also a stale target.
            matches = False
        status = "linked" if matches else "wrong_target"
        return {"path": str(path), "status": status, "target": str(target)}
    return {"path": str(path), "status": "conflict" if path.exists() else "missing", "target": None}


def _surface_status(path):
    if path is None:
        return {"status": "missing", "slots": [], "error": "No Live 12 Preferences.cfg found"}
    try:
        slots = parse_control_surface_slots(path.read_bytes())
    except FileNotFoundError as exc:
        return {"status": "missing", "slots": [], "error": str(exc)}
    except (ValueError, OSError) as exc:
        return {"status": "error", "slots": [], "error": str(exc)}
    return {"status": "parsed", "slots": [
        {"slot": index, "script_name": name, "input_port": input_port, "output_port": output_port}
        for index, (name, input_port, output_port) in enumerate(slots)
    ]}


def _bridge_ping(port):
    host = "127.0.0.1"
    ping = {"host": host, "port": port, "ok": False}
    try:
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (ValueError, TypeError):
        return {**ping, "error": "ABLETON_MCP_PORT must be an integer between 1 and 65535"}
    ping["port"] = port
    try:
        with socket.create_connection((host, port), timeout=2.0) as sock:
            write_frame(sock, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}, 2.0)
            reply = read_frame(sock, 2.0)
        if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or reply.get("id") != 1
                or not isinstance(reply.get("result"), dict) or reply["result"].get("ok") is not True):
            raise ValueError("Unexpected Ableton_MCP ping response")
    except (OSError, EOFError, ValueError, RecursionError) as exc:
        return {**ping, "error": str(exc)}
    result = reply["result"]
    return {
        **ping,
        "ok": True,
        "live_version": result.get("live_version"),
        "set_generation": result.get("set_generation"),
        "average_process_usage": result.get("average_process_usage"),
    }


def _log_status(path):
    if path is None:
        return {"lines": []}
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return {"lines": list(deque((line.rstrip() for line in stream if SCRIPT_NAME in line), maxlen=5))}
    except OSError as exc:
        return {"lines": [], "error": str(exc)}


def _path_status(paths):
    return {key: [str(p) for p in path] if isinstance(path, list) else str(path) if path else None
            for key, path in paths.items()}


def _script_link(directory, source, *, install=False, dry_run=False):
    path = directory / SCRIPT_NAME
    try:
        status = _link_status(path, source)
        if not install or status["status"] not in ("wrong_target", "missing"):
            return status
        if dry_run:
            return {**status, "status": "would_link", "target": str(source)}
        directory.mkdir(parents=True, exist_ok=True)
        if status["status"] == "missing":
            path.symlink_to(source, target_is_directory=True)
        else:
            with tempfile.TemporaryDirectory(prefix=f".{SCRIPT_NAME}.", dir=directory) as folder:
                tmp = Path(folder) / SCRIPT_NAME
                tmp.symlink_to(source, target_is_directory=True)
                if not path.is_symlink():
                    raise OSError(f"Not replacing a non-symlink: {path}")
                os.replace(tmp, path)
        return {**status, "status": "linked", "target": str(source)}
    except (OSError, RuntimeError) as exc:
        return {"path": str(path), "status": "error", "error": str(exc)}


_AUDIO_SETTING = re.compile(
    r"\b(?:audio\s+driver|driver\s+type|(?:input|output)\s+device|sample[\s_-]*rate|buffer[\s_-]*size)\s*[:=]",
    re.IGNORECASE,
)
_VST3 = re.compile(r"\bvst[\s-]*3(?!\d)", re.IGNORECASE)
_PLUGIN_SCAN = re.compile(r"scan|folder|director(?:y|ies)|\bpaths?\b", re.IGNORECASE)


def _settings_log_status(path):
    result = {"audio_lines": [], "plugin_lines": []}
    if path is None:
        return result
    audio, plugins = deque(maxlen=10), deque(maxlen=10)
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if _AUDIO_SETTING.search(line):
                    audio.append(line.rstrip("\r\n"))
                if _VST3.search(line) and _PLUGIN_SCAN.search(line):
                    plugins.append(line.rstrip("\r\n"))
    except OSError as exc:
        result["error"] = str(exc)
    return {**result, "audio_lines": list(audio), "plugin_lines": list(plugins)}


def inspect_settings(*, cfg_path=None, log_path=None, remote_scripts_dirs=None, wine_prefix=None):
    """Inspect local Live settings and recent log evidence without writing or using the bridge."""
    paths = discover_paths(cfg_path=cfg_path, log_path=log_path, remote_scripts_dirs=remote_scripts_dirs,
                           wine_prefix=wine_prefix)
    cfg = paths["preferences_cfg"]
    try:
        options = read_options_txt(cfg_path=cfg) if cfg is not None else _options_report(None, None)
    except OSError as exc:
        path = _options_path(None, cfg, None)
        options = {**_options_report(path, None), "exists": None, "error": str(exc)}
    return {"paths": _path_status(paths), "live_running": is_live_running(),
            "control_surface": _surface_status(cfg),
            "symlinks": [_script_link(p, paths["script_source"]) for p in paths["remote_scripts_dirs"]],
            "options_txt": options, "log": _settings_log_status(paths["log_txt"])}


def run_doctor(*, port=None, **path_overrides):
    """Read local installation state and issue only a read-only bridge ping."""
    paths = discover_paths(**path_overrides)
    return {"paths": _path_status(paths),
            "symlinks": [_script_link(p, paths["script_source"]) for p in paths["remote_scripts_dirs"]],
            "control_surface": _surface_status(paths["preferences_cfg"]),
            "live_running": is_live_running(),
            "bridge": _bridge_ping(os.environ.get("ABLETON_MCP_PORT", "3360") if port is None else port),
            "log": _log_status(paths["log_txt"])}


def _retry_command(slot, overrides):
    args = ["ableton-mcp", "setup"]
    if slot is not None:
        args += ["--slot", str(slot)]
    for key, flag in (("cfg_path", "--preferences"), ("wine_prefix", "--wine-prefix")):
        if overrides.get(key) is not None:
            args += [flag, str(overrides[key])]
    for path in overrides.get("remote_scripts_dirs") or ():
        args += ["--remote-scripts", str(path)]
    return subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)


def run_setup(slot=None, apply_running=False, dry_run=False, *, live_running=None, **path_overrides):
    """Install the script links and set the slot only when it's safe to write."""
    _check_slot(slot)
    paths = discover_paths(**path_overrides)
    source = paths["script_source"]
    if not (source / "__init__.py").is_file():
        raise ValueError(f"Remote Script source not found: {source}")
    links = [_script_link(p, source, install=True, dry_run=dry_run) for p in paths["remote_scripts_dirs"]]
    running = is_live_running() if live_running is None else live_running
    cfg = paths["preferences_cfg"]
    surface = _surface_status(cfg)
    configured = next((row["slot"] for row in surface["slots"] if row["script_name"] == SCRIPT_NAME), None)
    if configured is not None:
        surface = {"status": "already_enabled", "slot": configured, "backup": None}
    elif surface["status"] == "parsed":
        if running is not False and not apply_running:
            reason = "Live is running" if running else "Could not determine whether Live is running"
            surface = {"status": "skipped", "message": f"{reason}. Live overwrites Preferences.cfg on exit.",
                       "next_step": f"Quit Live completely, then run `{_retry_command(slot, path_overrides)}`."}
            if running is None:
                surface["next_step"] = ("Confirm Live is closed, then run `"
                                        f"{_retry_command(slot, path_overrides)} --apply-running`.")
        else:
            try:
                surface = enable_control_surface(cfg, slot=slot, dry_run=dry_run)
            except (OSError, ValueError) as exc:
                surface = {"status": "error", "error": str(exc)}
    return {"paths": _path_status(paths), "symlinks": links, "control_surface": surface,
            "live_running": running, "dry_run": dry_run}
