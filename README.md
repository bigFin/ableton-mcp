# Ableton MCP

A zero-dependency Model Context Protocol (MCP) server and Live 12 Python Remote Script for reading, editing, metering, and auditioning Ableton Live Sets directly from an AI client.

Core editing works on macOS, Windows, and Linux under Wine. Use `edit_scene` with `color_index` to color scenes, group edits with `batch`, and call `undo_redo` outside the batch to check or step through Live’s shared history.

- **Zero Max for Live, zero Node/npm/npx:** pure Python 3.11+ standard library MCP server (`bin/ableton-mcp`) talking to a hot-reloadable Live 12 Remote Script (`remote_script/Ableton_MCP`) over local TCP JSON-RPC (`127.0.0.1:3360`, 20 ms `Live.Base.Timer` drain, ~2 ms in-place hot reload).
- **Safe, musical Live editing:** `set_generation` optimistic concurrency guards, single-undo-step `batch` execution (up to 64 operations per tick), one-shot `edit_clip(action="create", notes=..., color_index=...)`, surgical `replace_pitch` / `replace_region` note edits, clip envelope automation, `.adg`/`.adv`/`.amxd` preset loading, and `create_set` / `open_set`.
- **Closed-loop audio feedback:** isolated PipeWire `capture_audio`, non-soloing per-track `meter_window`, loudness-matched 6-band + 16th-note groove `compare_audio`, pure-stdlib **Cyan (Mid) / Magenta (Side) 1:1 beat-grid `phrase_map` PNG**, and per-bar **`phrase_summary` JSON** with automatic bar-1 downbeat alignment.
- **Linux / Wine & hardware ergonomics:** self-setup and `doctor` diagnostics, guarded focus-free Wine Win32 `save_set` (`app_status`, `list_dialogs`, `flock` + `.als` mtime verification), and a Push 1 User-Mode 24-bit RGB/LCD SysEx utility (`bin/push1-pimp`).

## Architecture

```text
MCP Client (OpenCode / Claude / any stdio MCP host)
   │  newline-delimited MCP JSON-RPC (2024-11-05) over stdio
   ▼
bin/ableton-mcp  (Python 3.11+ stdlib, runs natively on the host)
   ├── 127.0.0.1:3360 (4-byte length-prefixed JSON-RPC, 4 MiB max)
   │     └── remote_script/Ableton_MCP  (inside Ableton Live 12)
   │           ├── TCP worker thread (queues requests; never touches LOM)
   │           └── 20 ms Live.Base.Timer / update_display() main-thread drain
   ├── PipeWire + FFmpeg (optional, Linux)  ──► capture_audio, compare_audio
   └── Wine Win32 helper (optional, Linux)  ──► app_status, list_dialogs, save_set
```

## Quickstart

### 1. Install the Remote Script

Quit Ableton Live, then run the built-in setup command from this checkout:

```sh
bin/ableton-mcp setup --dry-run   # preview links and Preferences.cfg slot
bin/ableton-mcp setup             # symlink Ableton_MCP and enable a free slot
```

`setup` symlinks `remote_script/Ableton_MCP` into the discovered Live 12 Remote Scripts directories, writes a timestamped backup of `Preferences.cfg`, and claims the first free Control Surface slot (or pass `--slot N` for `0–6`). If Live is open, `setup` creates the symlinks but skips editing `Preferences.cfg` so Live does not overwrite the change on exit.

Optionally expose the launcher on your `PATH` (keep the checkout in place):

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/ableton-mcp" "$HOME/.local/bin/ableton-mcp"
```

### 2. Verify with `doctor`

Start Ableton Live and run:

```sh
ableton-mcp doctor          # add --json for machine-readable output
```

`doctor` inspects discovered paths, Remote Script symlinks, all 7 Control Surface slots, recent `Ableton_MCP` lines from `Log.txt`, and pings `127.0.0.1:3360`. Both `setup` and `doctor` accept `--preferences PATH`, `--log PATH`, `--wine-prefix DIR`, and repeatable `--remote-scripts DIR`.

<details>
<summary>Manual Control Surface installation (if auto-setup does not match your layout)</summary>

1. Symlink or copy `remote_script/Ableton_MCP` into your Ableton `User Library/Remote Scripts/` directory:

   ```sh
   mkdir -p "/path/to/User Library/Remote Scripts"
   ln -s "/path/to/ableton-mcp/remote_script/Ableton_MCP" \
     "/path/to/User Library/Remote Scripts/Ableton_MCP"
   ```

2. Restart Live, open **Settings -> Link, Tempo & MIDI**, choose **Ableton_MCP** in one free **Control Surface** row, and leave **Input** and **Output** set to **None**.
3. Check `Log.txt` for `Ableton_MCP listening at 127.0.0.1:3360`.

</details>

### 3. Configure your MCP client

Point your MCP client at `ableton-mcp` as a local stdio command (running with no arguments starts the stdio MCP server):

**OpenCode** (`opencode.json`):

```json
{
  "mcp": {
    "ableton": {
      "type": "local",
      "command": ["/path/to/ableton-mcp/bin/ableton-mcp"],
      "enabled": true
    }
  }
}
```

**Standard MCP clients** (Claude Desktop / generic `mcpServers`):

```json
{
  "mcpServers": {
    "ableton": {
      "command": "/path/to/ableton-mcp/bin/ableton-mcp"
    }
  }
}
```

Start a session by calling `read_set` to confirm the bridge is live and obtain the current `set_generation` token.

## Tool Reference (32 tools)

All indices are zero-based. Session `clip_index` is the scene index (including empty slots). Where `track_type` is accepted, it defaults to `track` and also accepts `return` or `master` (index `0`). Pass `set_generation` from `read_set` to guard writes against switching Sets.

### Read & Inspect

| Tool | Purpose |
| --- | --- |
| `read_set` | Tempo, meter, scale, playback state, scenes, track summaries, freeze flags, and `set_generation`. |
| `read_track` | Mixer values, Session clip slots, nested rack chains/devices, and drum pads. |
| `read_clip` | Session or Arrangement clip timing and MIDI notes; supports `region`, `include_notes: false`, and Session `envelope` checks. |
| `read_device` | Raw and formatted (`str_for_value`) device parameters at a nested `device_path`. |
| `read_arrangement` | Arrangement clips for one track or all tracks with Arrangement clips, plus transport and loop state. |
| `library_search` | Bounded search over a Live Browser scope (`user_library`, `packs`, `sounds`, `drums`, `instruments`, `audio_effects`, `midi_effects`, `plugins`) returning exact paths and URIs. |

### Compose, Edit & Automate

| Tool | Purpose |
| --- | --- |
| `edit_scene` | Create, duplicate, rename, or delete a Session scene. Set launch BPM with `action: "tempo"` and `tempo: 140` or pass tempo on create, rename, or color. Disable with `tempo: null` or `tempo_enabled: false`. `read_set` reports both fields. The last scene cannot be deleted. |
| `edit_clip` | One-shot MIDI clip create (with optional `notes` and `color_index`), duplicate, delete, rename, or loop/marker/color settings in Session or Arrangement. |
| `edit_notes` | Append MIDI notes or surgically `replace_pitch`, `replace_region`, or `replace_all` without disturbing unaffected notes. |
| `edit_envelopes` | Read (sampled or event range), replace (steps), or clear a Session clip envelope for any device parameter or mixer `volume`, `pan`, or `send:<index>`. |
| `edit_device` | Set device parameters by name/index using raw `value` or human `display_value` (`"135 Hz"`, `"-1.5 dB"`, `"Analog Clip"`), or toggle Device On, with verified readback. |
| `edit_mixer` | Set volume (`gain` alias), pan, mute, solo, arm, or sends in Live's raw parameter units. |
| `edit_song` | Set tempo, scale, playhead (`current_song_time`), Arrangement loop, metronome, or `back_to_arranger`. |
| `create_track` | Append a MIDI or audio track without shifting existing track indices. |
| `rename_track` | Rename a regular, return, or master track. |
| `arrange_clip` | Copy a Session clip to the same track in Arrangement at a beat position. |
| `clear_arrangement` | Delete all Arrangement clips on one non-group track or across all non-group tracks. |
| `load_preset` | Load a `.adg`/`.adv`/`.amxd`/Browser preset onto an existing track by exact scope/path and restores prior track selection. |
| `undo_redo` | Check `status` or perform one `undo` or `redo` in Live’s shared history, including manual edits. Unavailable steps return `performed: false`. Use outside `batch` and refresh indices with `read_set` after a performed step. |
| `playback` | Start/stop transport, launch a scene or existing Session clip (refuses empty slots), stop a clip, or stop all clips. |
| `batch` | Run up to 64 ordered Live operations in a single main-thread tick and a single undo step (per-op results; no rollback on mid-batch error). |

### Audio Feedback & Phrase Maps

| Tool | Purpose |
| --- | --- |
| `capture_audio` | Capture Live's isolated stereo PipeWire output (`1–30 s` or `1–16 bars`, never starts playback) and measure EBU R128 LUFS, true/sample peak, RMS, crest, full/sub stereo correlation, 6-band RMS, and per-bar `phrase_summary` JSON with auto bar-1 downbeat alignment. Optional artifacts: `wav`, `spectrogram`, `phrase_map`. |
| `compare_audio` | Compare a captured WAV against any WAV/MP3/FLAC reference: loudness-matched 6-band spectral deltas, crest/correlation deltas, 16th-note low-end groove correlation, offset-aware `phrase_summary` diffs, and an optional stacked 1:1 beat-grid `phrase_map` PNG. |

Artifacts are only written when requested and saved under `$XDG_CACHE_HOME/ableton-mcp/captures/` (default `~/.cache/ableton-mcp/captures/`). The `phrase_map` PNG is rendered with a pure-stdlib PNG encoder and FFT (Cyan = Mid, Magenta = Side, 30 Hz–12 kHz log-frequency spectrogram, 20–140 Hz bass pulse strip, 120–2000 Hz Side/Mid width strip, and beat/bar grid lines) — no Pillow, NumPy, or Matplotlib required.

### Metering & Diagnostics

| Tool | Purpose |
| --- | --- |
| `read_meters` | Single instantaneous snapshot of per-track, return, and master output meters. |
| `meter_window` | Sample per-track output meters over `0.1–5.0 s` host-side without soloing or stalling Live's main thread, returning `peak_left`, `peak_right`, `peak_level`, `avg_level`, and `silent` flags. |
| `telemetry` | Live and embedded Python versions, CPU usage, `set_generation`, plus a timestamped audio-settings snapshot parsed from `Log.txt`. |
| `doctor` | Local installation diagnostics and bridge ping (works even when Live is offline). |
| `reload` | Developer tool: hot-reload `Ableton_MCP/operations.py` in-place inside Live (~2 ms) and return a fresh `set_generation`. |

### Set & Wine Lifecycle

| Tool | Purpose |
| --- | --- |
| `create_set` | Create a new named `.als` Set from Live's `DefaultLiveSet.als` template (refusing to overwrite existing files) and optionally open it in Live. |
| `open_set` | Launch an existing local `.als` file via the host launcher (non-blocking). |
| `app_status` | Read Live's Wine Win32 window state: Set name, dirty `*` flag, modal dialogs, held modifiers, and whether saving is safe. |
| `list_dialogs` | List visible modal dialogs or popups owned by Live's Wine process. |
| `save_set` | Guarded, focus-free Save (`Ctrl+S`) via Wine Win32 (`flock`-serialized): refuses on dialogs, held modifiers, `Untitled` Sets, or Set/generation mismatch, and optionally verifies `.als` mtime advancement. |

## Platform Support

| Capability | Linux (Wine) | macOS | Windows | Notes |
| --- | :---: | :---: | :---: | --- |
| Core LOM tools (`read_*`, `edit_*`, `batch`, `undo_redo`, `playback`, `library_search`, `load_preset`, `read_meters`, `meter_window`, `telemetry`, `reload`) | Yes | Yes | Yes | Pure Python stdlib over `127.0.0.1:3360`. |
| `setup`, `doctor`, `create_set`, `open_set` | Yes | Yes | Yes | Auto-discovers Wine prefix, macOS `Library/Preferences`, or Windows `%APPDATA%`. Linux `open_set` uses `ableton-live` on `PATH`. |
| `compare_audio` | Yes | Yes | Yes | Requires `ffmpeg` on `PATH`. |
| `capture_audio` | Yes | — | — | Requires Linux PipeWire (`pw-dump`, `pw-record --sample-count`, `pw-link`) and `ffmpeg`. Never captures a desktop sink monitor unless `allow_system_mix: true`. |
| `app_status`, `list_dialogs`, `save_set` | Yes | — | — | Uses `bin/ableton-win32-ctl.exe` under `ableton-wine` (or `ABLETON_WINE`). |
| `bin/push1-pimp` | Yes | — | — | Linux ALSA sequencer (`aconnect`, `aplaymidi`). |

## Push 1 User-Mode Utility

`bin/push1-pimp` drives an Ableton Push 1's 64-pad 24-bit RGB LEDs and 4-line LCD over ALSA MIDI SysEx without interfering with Live Mode:

```sh
bin/push1-pimp --mode palette --title "Live Set" --subtitle "128 BPM | F Minor"
bin/push1-pimp --mode wave --fps 10 --seconds 30
bin/push1-pimp --mode live     # return Push 1 to Live Mode
```

## Environment Variables

| Variable | Read by | Purpose |
| --- | --- | --- |
| `ABLETON_MCP_PORT` | Live & MCP server | Loopback TCP port (default `3360`). Set identically in both environments if changed. |
| `ABLETON_MCP_LOG` | MCP server | Explicit path to Live's `Log.txt`. |
| `ABLETON_MCP_PREFERENCES` | MCP server | Explicit path to Live's `Preferences.cfg`. |
| `ABLETON_MCP_REMOTE_SCRIPTS` | MCP server | Remote Scripts directories (`:` separated on Linux/macOS, `;` on Windows). |
| `ABLETON_USER_LIBRARY` | MCP server | Additional User Library root whose `Remote Scripts` subdirectory is included during discovery. |
| `ABLETON_TEMPLATE_ALS` | MCP server | Explicit `.als` template used by `create_set` when `template_path` is omitted. |
| `ABLETON_WINE` | MCP server | Explicit path to the Wine wrapper binary for `app_status` / `save_set`. |
| `WINEPREFIX` | MCP server | Wine prefix used for Linux path discovery (default `~/.wine-ableton`). |
| `XDG_CACHE_HOME` | MCP server | Base cache directory for saved audio artifacts (default `~/.cache`). |

## Security & Safety Notes

- The TCP bridge binds exclusively to `127.0.0.1` and is **unauthenticated**. Any local process that can reach loopback can edit the open Set — do not forward or expose the port.
- Always pass `set_generation` on write sequences, and test new workflows on a disposable Set.
- If a write times out after dispatch starts or the connection drops mid-call, inspect the Set with `read_set` / `read_track` before retrying.

## Development & Tests

```sh
make check
# Or directly:
python3 -m unittest discover -s tests -v
ruff check .
```

The test suite requires no Ableton Live, Wine, PipeWire daemon, or third-party Python packages (audio measurement tests use `ffmpeg` with synthetic WAVs and a fake PipeWire graph).

To rebuild the optional Wine Win32 helper (`bin/ableton-win32-ctl.exe`) from `win32/ableton_win32_ctl.c` with MinGW:

```sh
x86_64-w64-mingw32-gcc -O2 -Wall -Wextra -o bin/ableton-win32-ctl.exe win32/ableton_win32_ctl.c -luser32
```

## License

[MIT](LICENSE)
