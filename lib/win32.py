"""Guarded, focus-free Win32 application control for Ableton Live under Wine."""

import fcntl
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
HELPER_EXE = ROOT / "bin" / "ableton-win32-ctl.exe"
LOCK_PATH = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / "ableton-mcp-win32.lock"


def find_ableton_wine():
    override = os.environ.get("ABLETON_WINE")
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return str(path)
        raise RuntimeError(f"ABLETON_WINE does not exist: {path}")
    on_path = shutil.which("ableton-wine")
    if on_path:
        return on_path
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
                if b"Ableton Live" not in cmdline:
                    continue
                env_raw = (entry / "environ").read_bytes().split(b"\x00")
            except OSError:
                continue
            for item in env_raw:
                if item.startswith(b"WINESERVER="):
                    wineserver = Path(item.split(b"=", 1)[1].decode("utf-8", "replace"))
                    candidate = wineserver.parent / "ableton-wine"
                    if candidate.is_file():
                        return str(candidate)
    raise RuntimeError("Could not locate ableton-wine; ensure it is on PATH or set ABLETON_WINE")


@contextmanager
def _win32_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _run_helper(args, timeout=15.0, runner=None):
    if runner is not None:
        return runner(args, timeout)
    if not HELPER_EXE.is_file():
        raise RuntimeError(f"Missing Win32 helper binary: {HELPER_EXE}")
    wine = find_ableton_wine()
    env = os.environ.copy()
    env.setdefault("WINEDEBUG", "-all")
    proc = subprocess.run(
        [wine, str(HELPER_EXE), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
    raise RuntimeError(f"ableton-win32-ctl returned no JSON ({detail})")


def app_status(runner=None):
    with _win32_lock():
        payload = _run_helper(["status"], timeout=10.0, runner=runner)
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or f"app_status failed: {payload.get('outcome')}")
    return payload


def list_dialogs(runner=None):
    status = app_status(runner=runner)
    return {
        "hwnd": status["hwnd"],
        "live_pid": status["live_pid"],
        "enabled": status["enabled"],
        "popup_blocking": status["popup_blocking"],
        "modal_dialogs": status["modal_dialogs"],
    }


def save_set(expected_set=None, als_path=None, wait_ms=5000, set_generation=None,
             read_generation=None, runner=None, *, force: bool = False):
    if type(force) is not bool:
        raise ValueError("force must be a boolean")
    if isinstance(wait_ms, bool) or not isinstance(wait_ms, int) or not 200 <= wait_ms <= 30000:
        raise ValueError("wait_ms must be an integer between 200 and 30000")
    if expected_set is not None and (not isinstance(expected_set, str) or not expected_set.strip()):
        raise ValueError("expected_set must be a non-empty string")
    if als_path is not None and (not isinstance(als_path, str) or not als_path.strip()):
        raise ValueError("als_path must be a non-empty string")

    target_als = Path(als_path).expanduser() if als_path is not None else None
    with _win32_lock():
        if set_generation is not None:
            if read_generation is None:
                raise RuntimeError("Cannot verify set_generation without a Live bridge reader")
            current = read_generation()
            if current != set_generation:
                return {
                    "ok": False,
                    "outcome": "wrong_set",
                    "dispatched": False,
                    "expected_generation": set_generation,
                    "actual_generation": current,
                }

        mtime_before = None
        if target_als is not None:
            if not target_als.is_file():
                raise ValueError(f"als_path does not exist: {target_als}")
            mtime_before = target_als.stat().st_mtime_ns
            if expected_set is None:
                expected_set = target_als.stem

        args = ["save-force" if force else "save", str(wait_ms)]
        if expected_set is not None:
            args.append(expected_set)

        deadline = monotonic() + wait_ms / 1000.0
        payload = _run_helper(args, timeout=max(10.0, wait_ms / 1000.0 + 5.0), runner=runner)
        outcome = payload.get("outcome")
        if target_als is not None and (outcome == "saved_title_cleared" or (
                force and payload.get("dispatched") and outcome in ("dispatched_unverified", "timeout_outcome_unknown")
        )):
            # A clean title immediately after forced dispatch proves nothing. Give
            # Live the remaining wait budget to write or replace the .als file.
            while True:
                try:
                    changed = target_als.stat().st_mtime_ns > mtime_before
                except FileNotFoundError:
                    changed = False
                remaining = deadline - monotonic() if force else 0.0
                if changed or remaining <= 0:
                    break
                sleep(min(0.05, remaining))
            payload.update(als_path=str(target_als), als_mtime_changed=changed, ok=changed,
                           outcome="saved_verified" if changed else "timeout_outcome_unknown")
    return payload
