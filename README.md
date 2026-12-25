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

## Tool Reference (55 tools)

All indices are zero-based. Session `clip_index` is the scene index (including empty slots). Where `track_type` is accepted, it defaults to `track` and also accepts `return` or `master` (index `0`). Pass `set_generation` from `read_set` to guard writes against switching Sets.

### Read & Inspect

| Tool | Purpose |
| --- | --- |
| `read_set` | Tempo, meter, scale, playback state, scenes, track summaries, freeze flags, and `set_generation`. |
| `read_track` | Mixer values, Session clip slots, nested rack chains/devices, and drum pads. |
| `read_clip` | Session or Arrangement clip timing and MIDI notes; supports `region`, `include_notes: false`, and Session `envelope` checks. |
| `analyze_midi_clip` | Read-only musical diagnostics for a Session or Arrangement MIDI clip or inline notes: scale fit, chord density, bass motion, kick placement, rests, offbeat repetition, and velocity. |
| `read_device` | Raw and formatted (`str_for_value`) device parameters at a nested `device_path`. |
| `read_arrangement` | Arrangement clips for one track or all tracks with Arrangement clips, plus transport and loop state. |
| `find_tracks` | Filter regular tracks by case-insensitive name substring, kind (MIDI, audio, or group), or mute, solo, and arm state without reading clip slots. |
| `track_chain_summary` | Compact overview of one track's devices, enabled states, and key parameters. |
| `library_search` | Bounded search over a Live Browser scope (`user_library`, `packs`, `sounds`, `drums`, `instruments`, `audio_effects`, `midi_effects`, `plugins`) returning exact paths and URIs. |

#### Analyze a MIDI clip

Call `analyze_midi_clip` with **one** source:

- **Live:** `{"track_index":0,"clip_index":1,"role":"bass"}` reads a Session slot. Set `arrangement: true` to use the clip index on that track in Arrangement instead. Include the current `set_generation` from `read_set` to reject stale indices. Audio clips and empty slots are errors.
- **Inline:** `{"length_beats":4,"notes":[{"pitch":60,"start_time":0,"duration":0.5,"velocity":96}],"root":"C","scale":"major"}` works without Live. Use clip-relative quarter-note beats and an integer MIDI pitch (0–127). Duration and clip length must be positive. Velocity defaults to 100 (range 0–127), and `mute` defaults to `false`. Only these note fields affect the report. An empty `notes` list is valid. Inline analysis assumes 4/4; Live analysis uses the clip's time signature when available. Both modes accept up to 8,192 notes.

Set `role` to `bass`, `chords`, `drums`, or `melody` to override the default `auto` inference. To check pitch against a scale, supply `root` and `scale` together (for example `F#` and `minor pentatonic`). With neither supplied, Live analysis uses the Set's enabled scale when recognized and available. Inline clips without an explicit scale, and clips analyzed as drums, have no scale-fit score.

The report includes note counts, pitch range, `in_scale_ratio`, out-of-scale notes, `max_polyphony`, `dense_cluster_beats`, occupancy/rest ratios, offbeat runs, offbeat kick count, bass pitch-class count, velocity statistics, `warnings`, and a `summary`. Muted notes count toward the total but do not affect diagnostics. Live beat positions are relative to the loop start (or start marker for unlooped clips). The note statistics describe the clip's stored notes; occupancy only counts time within the clip length. Treat warnings as prompts to listen, not rules about what sounds good. This tool does not edit the Set, start playback, or run inside `batch`.

### Compose, Edit & Automate

| Tool | Purpose |
| --- | --- |
| `edit_scene` | Create, duplicate, rename, or delete a Session scene. Set launch BPM with `action: "tempo"` and `tempo: 140` or pass tempo on create, rename, or color. Disable with `tempo: null` or `tempo_enabled: false`. `read_set` reports both fields. The last scene cannot be deleted. |
| `build_scene` | Append a scene (`scene_index: -1`) or fill empty slots in an existing scene with MIDI clips, notes, and stepped envelopes across multiple tracks in one undo step. |
| `color_scenes` | Apply one `color_index` to multiple Session scenes in a single undo step. |
| `edit_clip` | One-shot MIDI clip create (with optional `notes` and `color_index`), duplicate, delete, rename, or loop/marker/color settings in Session or Arrangement. |
| `edit_notes` | Append MIDI notes or surgically `replace_pitch`, `replace_region`, or `replace_all` without disturbing unaffected notes. |
| `edit_envelopes` | Read (sampled or event range), replace (steps or ramps), or clear a Session clip envelope for a device parameter or mixer `volume`, `pan`, or `send:<index>`. |
| `edit_device` | Set device parameters by name/index using raw `value` or human `display_value` (`"135 Hz"`, `"-1.5 dB"`, `"Analog Clip"`), or toggle Device On, with verified readback. |
| `delete_device` | Remove a device by `device_path` from a regular, return, or master track, including inside racks. |
| `edit_mixer` | Set volume (`gain` alias), pan, mute, solo, arm, or sends in Live's raw parameter units. |
| `snapshot_mixer` | Save, restore, list, or delete in-memory snapshots of regular-track mute, solo, and arm state for the current Set. Restore refuses if the track layout changed. |
| `edit_song` | Set tempo, scale, playhead (`current_song_time`), Arrangement loop, metronome, or `back_to_arranger`. |
| `create_track` | Append a MIDI or audio track without shifting existing track indices. |
| `rename_track` | Rename a regular, return, or master track. |
| `arrange_clip` | Copy a Session clip to the same track in Arrangement at a beat position. |
| `arrange_scene` | Copy populated Session clips from a scene to their own tracks in Arrangement at a beat position. Optionally filter by `track_indices`; one undo step covers the copy. |
| `cue_points` | List, jump to, create, rename, or delete Arrangement locators. Create at a time in beats or at the stopped playhead; select existing locators by index or exact, unambiguous name. |
| `clear_arrangement` | Delete all Arrangement clips on one non-group track or across all non-group tracks. |
| `load_preset` | Load a `.adg`/`.adv`/`.amxd`/Browser preset onto an existing track by exact scope/path and restores prior track selection. |
| `undo_redo` | Check `status` or perform one `undo` or `redo` in Live’s shared history, including manual edits. Unavailable steps return `performed: false`. Use outside `batch` and refresh indices with `read_set` after a performed step. |
| `playback` | Start/stop transport, launch a scene or existing Session clip (refuses empty slots), stop a clip, or stop all clips. |
| `batch` | Run up to 64 ordered Live operations in a single main-thread tick and a single undo step (per-op results; no rollback on mid-batch error). |

### Audio Feedback & Mix QA

| Tool | Purpose |
| --- | --- |
| `capture_audio` | Capture Live's isolated stereo PipeWire output (`1–30 s` or `1–16 bars`, subject to the 30 s cap) without starting playback. Measures LUFS, peaks, RMS, crest, stereo correlation, and six-band RMS. Includes a per-bar `phrase_summary` when BPM is known. Optional artifacts: `wav`, `spectrogram`, `phrase_map`. |
| `audition_scene` | Launch a Session scene, capture a bar-length window via PipeWire, sample track meters, and attempt to stop playback even on error. Refuses to interrupt playback unless `interrupt: true`. Optionally compare with `reference_path`. |
| `compare_audio` | A/B compare two local audio files (WAV/MP3/FLAC) via `reference_path` and `target_path` (or `candidate_path`): integrated LUFS, true peak, crest, stereo/low-end side width, raw and loudness-matched six-band spectral deltas, duration delta, and plain-English summary verdicts. With `bpm`, add low-end groove correlation and offset-aware phrase diffs. Optionally save a stacked `phrase_map` PNG. |
| `analyze_audio` | Measure a local WAV/MP3/FLAC for loudness, true peak, crest, transient spikiness, stereo and sub-bass correlation, mono drop, and spectral balance. Optional `bpm` and downbeat `offset_s` add per-bar RMS, peak, and silence; requests exceeding 4,096 bars are rejected. |
| `mix_assert` | Check a local audio file against `club_master`, `warm_teaser`, `riddim_space`, or `heavy_rave`. Returns pass/fail, warnings, and fix hints; accepts threshold `overrides`. |
| `analyze_groove` | Measure swing, timing ahead of or behind the grid, 16-step onset density, offbeat kick ratio, and monotony against a supplied `bpm` and optional downbeat `offset_s`. |
| `decompose_audio` | Measure four crossover bands, Mid/Side balance, and transient-to-sustain contrast. Set `write_stems: true` for band and Mid/Side WAVs, optionally in `output_dir`. Existing files are not overwritten. |
| `detect_masking` | Screen two to eight time-aligned stems for pairwise six-band masking (0–100), report the worst bands and fix hints, and estimate ducking depth where measurable. |

Capture and comparison artifacts are saved under `$XDG_CACHE_HOME/ableton-mcp/captures/` (default `~/.cache/ableton-mcp/captures/`). A reference comparison in `audition_scene` saves a WAV automatically. The `phrase_map` PNG uses a standard-library encoder and FFT: cyan is Mid, magenta is Side, and beat/bar grid lines require BPM. No Pillow, NumPy, or Matplotlib required.

### Metering & Diagnostics

| Tool | Purpose |
| --- | --- |
| `read_meters` | Single instantaneous snapshot of per-track, return, and master output meters. |
| `meter_window` | Sample per-track output meters over `0.1–5.0 s` host-side without soloing or stalling Live's main thread, returning `peak_left`, `peak_right`, `peak_level`, `avg_level`, and `silent` flags. |
| `telemetry` | Live and embedded Python versions, CPU usage, `set_generation`, plus a timestamped audio-settings snapshot parsed from `Log.txt`. |
| `doctor` | Local installation diagnostics and bridge ping (works even when Live is offline). |
| `reload` | Developer tool: hot-reload `Ableton_MCP/operations.py` in-place inside Live (~2 ms) and return a fresh `set_generation`. |

### Live Setup & Lifecycle

| Tool | Purpose |
| --- | --- |
| `open_live` | Launch Live, optionally with an existing `.als` file. Set `wait_for_bridge: true` to wait for and report bridge readiness. |
| `close_live` | Request a graceful quit and report whether Live exited. If Wine window status is available, refuse dirty Sets or blocking dialogs unless `force: true`. Optional `save_first` uses the guarded Wine save helper; a failed save cancels the close. |
| `setup_live` | MCP equivalent of CLI `setup`: install or repair Remote Script links and enable a Control Surface slot. Supports `dry_run`; close Live before editing `Preferences.cfg`. |
| `inspect_settings` | Read Control Surface slots, Remote Script links, `Options.txt` entries, and recent audio/plugin log lines without the bridge. |
| `diagnose_midi` | Read the latest logged Control Surface slots and up to 50 script/handshake events from the latest Live launch. Warns about duplicate slots and suggests how to re-handshake. Lists ALSA MIDI ports on Linux when `aconnect` or `amidi` is installed. Optionally pass `set_push1_brightness` (0–127) to send a brightness setting via `aseqsend` to a single detected Push 1 Live Port. |
| `refresh_control_surfaces` | With the bridge running, try to recover loaded Control Surfaces after a controller power cycle without restarting Live. Optionally filter by case-insensitive class-name substring (`name`) or zero-based `slot` (0–15); if both are supplied, both must match. |
| `configure_options_txt` | Add, update, or remove Live options by key via `add` and `remove`. Writes are atomic and back up an existing file; `dry_run` previews changes. |
| `create_set` | Create a new named `.als` Set from Live's `DefaultLiveSet.als` template (refusing to overwrite existing files) and optionally open it in Live. |
| `open_set` | Launch an existing local `.als` file via the host launcher (non-blocking). |
| `app_status` | Read Live's Wine Win32 window state: Set name, dirty `*` flag, modal dialogs, held modifiers, and whether saving is safe. |
| `list_dialogs` | List visible modal dialogs or popups owned by Live's Wine process. |
| `save_set` | Guarded, focus-free Save (`Ctrl+S`) via Wine Win32 (`flock`-serialized): refuses on dialogs, held modifiers, `Untitled` Sets, or Set/generation mismatch, and optionally verifies `.als` mtime advancement. |

For example, call `refresh_control_surfaces` with `{"name":"Push"}` to target Push scripts. With neither filter, it tries every loaded surface except the MCP bridge. By default it runs the port-settings hook, refreshes state, and requests a MIDI map rebuild, where supported. Set `rehandshake: false` to skip only the port-settings hook. The result gives the number of matching surfaces (`count`), with the slot, class, actions that completed, and any errors for each match. A completed hook does not confirm that the controller reconnected.

## Platform Support

| Capability | Linux (Wine) | macOS | Windows | Notes |
| --- | :---: | :---: | :---: | --- |
| Core LOM tools (`read_*`, `edit_*`, `batch`, `undo_redo`, `playback`, `library_search`, `load_preset`, `read_meters`, `meter_window`, `telemetry`, `reload`) | Yes | Yes | Yes | Pure Python stdlib over `127.0.0.1:3360`. |
| `setup_live`, `doctor`, `inspect_settings`, `configure_options_txt`, `create_set` | Yes | Yes | Yes | Uses the platform's Live preferences or installation paths. |
| `diagnose_midi` | Yes | Yes | Yes | Log diagnostics work on all three platforms. ALSA port listing and optional Push 1 brightness are Linux-only. |
| `refresh_control_surfaces` | Yes | Yes | Yes | Requires the running bridge; available hooks depend on the loaded Control Surface scripts. |
| `open_live`, `open_set`, `close_live` | Yes | Yes | Yes | Linux launch uses `ableton-live` on `PATH`; close needs a supported window manager command. Dirty/dialog checks and `save_first` use the Wine helper, not the native launchers. |
| `analyze_midi_clip` | Yes | Yes | Yes | Pure Python stdlib. Inline notes work without Live; clip indices require the running bridge. |
| Offline audio analysis (`compare_audio`, `analyze_audio`, `mix_assert`, `analyze_groove`, `decompose_audio`, `detect_masking`) | Yes | Yes | Yes | Uses `ffmpeg` on `PATH`; no running Live instance required. |
| `capture_audio`, `audition_scene` | Yes | — | — | Requires Linux PipeWire (`pw-dump`, `pw-record --sample-count`, `pw-link`) and `ffmpeg`. Never captures a desktop sink monitor unless `allow_system_mix: true`. |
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
