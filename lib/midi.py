"""Host-side MIDI diagnostics for Ableton Live and its Control Surfaces."""

import re
import shutil
import subprocess
import sys
from collections import deque

from lib.setup import discover_paths

_SLOT = re.compile(
    r'^\s*MidiRemoteScript\s+(\d+)\s+\[Control Surface="([^"]*)"\s+Input="([^"]*)"\s+Output="([^"]*)"\]'
)
_TIMESTAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
_LAUNCH = re.compile(rf"^{_TIMESTAMP}:\s+info:\s+Started: Live\b")
_SCRIPT_LOG = re.compile(rf"^({_TIMESTAMP}):\s+\w+:\s+(?:Python|RemoteScriptMessage|Control Surface):\s*(.*)")
_SCRIPT_EVENTS = (
    ("handshake_failed", re.compile(r"\b(?:handshake failed|harakiri)\b", re.IGNORECASE)),
    ("handshake_succeeded", re.compile(r"\bhandshake succee?ded\b", re.IGNORECASE)),
    ("script_loaded", re.compile(r"\bscript loaded\b", re.IGNORECASE)),
    ("script_unloaded", re.compile(r"\bscript unloaded\b", re.IGNORECASE)),
)
_PUSH_USER_PORT = re.compile(r"\b(?:User Port|MIDI(?:IN|OUT)2)\b", re.IGNORECASE)
_PUSH_LIVE_PORT = "Ableton Push Live Port"


def _midi_log(path):
    result = {"path": str(path) if path is not None else None, "slots": [], "events": []}
    if path is None:
        return {**result, "status": "missing", "error": "No Live 12 Log.txt found"}
    slots, events = {}, deque(maxlen=50)
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if _LAUNCH.match(line):
                    # Live appends launches to the same log. Don't carry stale slots or failures forward.
                    slots.clear()
                    events.clear()
                slot_match = _SLOT.match(line)
                if slot_match:
                    row, script_name, input_port, output_port = slot_match.groups()
                    slot = int(row) - 1  # MCP indices are zero-based; Log.txt uses row numbers.
                    if slot >= 0:
                        slots[slot] = {"slot": slot, "script_name": script_name,
                                       "input_port": input_port, "output_port": output_port}
                script_match = _SCRIPT_LOG.match(line)
                if script_match:
                    timestamp, message = script_match.groups()
                    for kind, pattern in _SCRIPT_EVENTS:
                        if pattern.search(message):
                            events.append({"type": kind, "timestamp": timestamp, "message": message.rstrip()})
                            break
    except FileNotFoundError as exc:
        return {**result, "status": "missing", "error": str(exc)}
    except OSError as exc:
        return {**result, "status": "error", "error": str(exc)}
    return {**result, "status": "parsed" if slots or events else "no_data",
            "slots": [slots[slot] for slot in sorted(slots)], "events": list(events)}


def _duplicate_surfaces(slots):
    surfaces = {}
    for row in slots:
        name = row["script_name"].strip().casefold()
        if name not in ("", "none"):
            surfaces.setdefault(name, []).append(row)

    warnings = []
    for name, rows in surfaces.items():
        if len(rows) < 2:
            continue
        script = rows[0]["script_name"]
        numbers = ", ".join(str(row["slot"] + 1) for row in rows)
        message = f"{script} is configured in multiple Control Surface rows ({numbers})."
        next_step = ("If only one controller is intended, clear the duplicate row(s) in Live's MIDI settings. "
                     "Set the primary Control Surface to None and back to re-handshake.")
        if name == "push":
            user_rows = [row for row in rows if any(_PUSH_USER_PORT.search(row[key])
                         for key in ("input_port", "output_port"))]
            live_rows = [row for row in rows if all(row[key].strip().casefold() in ("ableton push", _PUSH_LIVE_PORT.casefold())
                         for key in ("input_port", "output_port"))]
            if user_rows:
                user_numbers = ", ".join(str(row["slot"] + 1) for row in user_rows)
                message += f" Row(s) {user_numbers} use the Push User Port, which can collide with the Live Port handshake."
                if len(live_rows) == 1:
                    primary = live_rows[0]["slot"] + 1
                    next_step = (f"If only one Push is intended, clear the duplicate User Port row(s) ({user_numbers}) "
                                 f"in Live's MIDI settings. Set the primary Live Port row ({primary}) to None "
                                 "and back to Push to re-handshake.")
        warnings.append({"script_name": script, "slots": [row["slot"] for row in rows],
                         "message": message, "next_step": next_step})
    return warnings


def _run_alsa(command, *args):
    executable = shutil.which(command)
    if not executable:
        return {"status": "unavailable", "error": f"{command} not found on PATH"}
    try:
        proc = subprocess.run([executable, *args], capture_output=True, text=True, errors="replace", timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "error", "error": f"{command}: {exc}"}
    if proc.returncode:
        return {"status": "error", "error": proc.stderr.strip() or f"{command} exited with status {proc.returncode}"}
    return {"status": "ok", "lines": proc.stdout.splitlines()}


def _set_push1_brightness(value):
    # aseqsend lists writable ports. Never guess an address or use the User Port.
    probe = _run_alsa("aseqsend", "-l")
    if probe["status"] != "ok":
        return {**probe, "value": value}
    port_line = re.compile(rf"^\s*(\d+:\d+)\s+.+?\s{{2,}}{re.escape(_PUSH_LIVE_PORT)}\s*$")
    ports = {match[1] for line in probe["lines"] if (match := port_line.match(line))}
    if len(ports) != 1:
        error = (f"Multiple {_PUSH_LIVE_PORT} destinations found; connect only the intended Push 1"
                 if ports else f"{_PUSH_LIVE_PORT} not found in aseqsend -l")
        return {"status": "skipped", "value": value, "error": error}
    port, = ports
    sysex = f"F0 47 7F 15 7C 00 01 {value:02X} F7"
    sent = _run_alsa("aseqsend", "-p", port, sysex)
    result = {"value": value, "port": port, "sysex": sysex}
    if sent["status"] != "ok":
        return {**result, **sent}
    return {**result, "status": "sent"}


def diagnose_midi(set_push1_brightness: int | None = None, *, log_path=None):
    """Inspect Live's logged MIDI slots and handshake events without using the bridge."""
    if set_push1_brightness is not None and (type(set_push1_brightness) is not int or not 0 <= set_push1_brightness <= 127):
        raise ValueError("set_push1_brightness must be an integer from 0 to 127 or null")
    log = _midi_log(discover_paths(log_path=log_path)["log_txt"])
    result = {"log": log, "warnings": _duplicate_surfaces(log["slots"])}
    if sys.platform == "linux":
        result["alsa"] = {"status": "checked", **{name: _run_alsa(name, "-l") for name in ("aconnect", "amidi")}}
        if set_push1_brightness is not None:
            result["brightness"] = _set_push1_brightness(set_push1_brightness)
    else:
        result["alsa"] = {"status": "skipped", "reason": "ALSA is Linux-only"}
        if set_push1_brightness is not None:
            result["brightness"] = {"status": "skipped", "value": set_push1_brightness,
                                    "reason": "Push 1 brightness via ALSA is Linux-only"}
    return result
