"""Host-side PipeWire capture, FFmpeg measurements, and scene audition orchestration."""

import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
import zlib
from array import array
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from statistics import median
from time import monotonic, sleep

RATE = 48_000
BANDS = ((20, 60), (60, 120), (120, 350), (350, 2000), (2000, 6000), (6000, 20000))
LINK_WARMUP = 0.5
FIR_DELAY = 0.1


def checked(run, command, timeout=5):
    try:
        result = run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     timeout=timeout, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{command[0]} is required for capture_audio and was not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{command[0]} timed out during audio capture") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{command[0]} failed: {exc.stderr.decode(errors='replace').strip() or exc.returncode}") from exc
    return result


def graph(run):
    return json.loads(checked(run, ["pw-dump"]).stdout)


def objects(graph_dump, kind):
    for obj in graph_dump:
        if obj.get("type") == f"PipeWire:Interface:{kind}":
            yield obj["id"], obj.get("info", {}).get("props", {})


def stereo_ports(graph_dump, node, direction, monitor=False):
    ports = [(i, p) for i, p in objects(graph_dump, "Port") if p.get("node.id") == node
             and p.get("port.direction") == direction and (not monitor or p.get("port.monitor") is True)]
    named = {p.get("audio.channel"): i for i, p in ports}
    if "FL" in named and "FR" in named:
        return named["FL"], named["FR"]
    if len(ports) == 2:  # PipeASIO uses ordered out_1/out_2 without audio.channel labels.
        return tuple(i for i, _ in sorted(ports, key=lambda item: item[1].get("port.id", item[0])))
    return None


def default_sink(graph_dump):
    for obj in graph_dump:
        if obj.get("props", {}).get("metadata.name") == "default":
            for entry in obj.get("metadata", []):
                if entry.get("key") == "default.audio.sink" and entry.get("subject") == 0:
                    value = entry["value"]
                    return (json.loads(value) if isinstance(value, str) else value)["name"]
    raise RuntimeError("PipeWire did not report a default output sink for system mix capture")


def resolve_target(graph_dump, target, allow_system_mix):
    nodes = list(objects(graph_dump, "Node"))
    if target is None:
        matches = [(i, p) for i, p in nodes if p.get("media.class") not in ("Audio/Sink", "Stream/Input/Audio")
                   and any(word in str(p.get(key, "")).casefold() for word in ("ableton", "pipeasio")
                           for key in ("node.name", "node.description", "application.name"))
                   and stereo_ports(graph_dump, i, "out")]
        if not matches:
            if not allow_system_mix:
                raise RuntimeError("No dedicated stereo Ableton/PipeASIO output found; system mix was not captured")
            target = default_sink(graph_dump)
    if target is not None:
        matches = [(i, p) for i, p in nodes if str(target) in (str(i), p.get("node.name"))]
    if len(matches) != 1:
        raise RuntimeError("No unique PipeWire capture node found; pass its exact node name or ID as target")
    node, props = matches[0]
    sink = props.get("media.class") == "Audio/Sink"
    if sink and not allow_system_mix:
        raise ValueError("Capturing a PipeWire sink monitor requires allow_system_mix=true")
    ports = stereo_ports(graph_dump, node, "out", monitor=sink)
    if not ports:
        raise RuntimeError("The requested PipeWire node has no identifiable stereo output pair")
    return node, props, ports


def record(path, frames, target, allow_system_mix, run, popen):
    node, props, outputs = resolve_target(graph(run), target, allow_system_mix)
    # WirePlumber may not auto-link to PipeASIO duplex nodes. Disable
    # auto-linking entirely and connect exactly the two selected output ports.
    name = f"ableton-mcp-{path.parent.name}"
    warmup = round(RATE * LINK_WARMUP)
    command = ["pw-record", "--target", "0", "--properties",
               f'{{ node.name = "{name}" node.dont-reconnect = true }}',
               "--rate", str(RATE), "--channels", "2", "--channel-map", "stereo", "--format", "s16",
               "--sample-count", str(frames + warmup), str(path)]
    try:
        recorder = popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise RuntimeError("pw-record is required for capture_audio and was not found on PATH") from exc
    try:
        deadline = monotonic() + 3
        inputs = None
        while monotonic() < deadline and recorder.poll() is None:
            snapshot = graph(run)
            for index, p in objects(snapshot, "Node"):
                if p.get("node.name") == name:
                    inputs = stereo_ports(snapshot, index, "in")
                    if inputs:
                        break
            if inputs:
                break
            sleep(0.02)
        if not inputs:
            raise RuntimeError("pw-record did not expose stereo input ports")
        link_started = monotonic()
        for output, input_port in zip(outputs, inputs):
            checked(run, ["pw-link", "-w", str(output), str(input_port)], timeout=1)
        if monotonic() - link_started >= LINK_WARMUP:
            raise RuntimeError("PipeWire did not link both stereo channels in time; retry the capture")
        snapshot = graph(run)
        links = [(p.get("link.output.node"), p.get("link.output.port"), p.get("link.input.port"))
                 for _, p in objects(snapshot, "Link") if p.get("link.input.port") in inputs]
        if (sorted(links) != sorted((node, output, input_port) for output, input_port in zip(outputs, inputs))
                or (node, props.get("object.serial")) not in
                {(i, p.get("object.serial")) for i, p in objects(snapshot, "Node")}):
            raise RuntimeError("PipeWire capture links did not match the selected node and stereo ports")
        _, error = recorder.communicate(timeout=(frames + warmup) / RATE + 5)
        # pw-record 1.6.12 returns 1 even when --sample-count completes. The
        # WAV header and exact frame count below distinguish that from failure.
        if recorder.returncode not in (0, 1):
            raise RuntimeError(f"pw-record failed: {error.decode(errors='replace').strip() or recorder.returncode}")
        try:
            with wave.open(str(path), "rb") as stream:
                check_wav(stream, frames + warmup)
                stream.setpos(warmup)
                pcm = stream.readframes(frames)
            if len(pcm) != frames * 4:
                raise ValueError("truncated WAV")
        except (EOFError, OSError, ValueError, wave.Error) as exc:
            raise RuntimeError(f"pw-record did not finish a complete stereo WAV: {exc}") from exc
        with wave.open(str(path), "wb") as stream:
            stream.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
            stream.writeframes(pcm)
        return props.get("node.name") or str(node)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("pw-record timed out; check that the selected PipeWire output is running") from exc
    finally:
        if recorder.poll() is None:
            recorder.kill()
        recorder.communicate()


def check_wav(stream, frames=None):
    if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (RATE, 2, 2):
        raise ValueError("expected 48 kHz stereo signed 16-bit PCM")
    if stream.getnframes() == 0 or (frames is not None and stream.getnframes() != frames):
        raise ValueError("unexpected WAV length")


def samples(raw, typecode):
    values = array(typecode, raw)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def db(amplitude):
    return 20 * math.log10(amplitude) if amplitude > 0 else None


def correlation(values):
    left, right = values[::2], values[1::2]
    n = len(left)
    left_sum, right_sum = sum(left), sum(right)
    left_var = sum(x * x for x in left) - left_sum * left_sum / n
    right_var = sum(y * y for y in right) - right_sum * right_sum / n
    if left_var <= 0 or right_var <= 0:
        return None
    covariance = sum(x * y for x, y in zip(left, right)) - left_sum * right_sum / n
    return max(-1.0, min(1.0, covariance / math.sqrt(left_var * right_var)))


def filtered_samples(path, frames, expression, run):
    # Linear-phase FIR rejects out-of-band energy without shifting L/R in
    # relation to each other. Trim its fixed group delay and the flushed tail.
    delay = round(FIR_DELAY * RATE)
    filters = (f"firequalizer=gain='if({expression},0,-120)':delay={FIR_DELAY}:accuracy=2,"
               f"atrim=start_sample={delay}:end_sample={delay + frames}")
    raw = checked(run, ["ffmpeg", "-v", "error", "-i", str(path), "-af", filters, "-f", "f32le", "-"],
                  timeout=15).stdout
    if len(raw) != frames * 8:
        raise RuntimeError("FFmpeg returned an incomplete filtered stereo signal")
    return samples(raw, "f")


def analyze(path, run):
    with wave.open(str(path), "rb") as stream:
        check_wav(stream)
        frames = stream.getnframes()
        pcm = samples(stream.readframes(frames), "h")
    if len(pcm) != frames * 2:
        raise ValueError("WAV samples are truncated")
    peak = max(abs(x) for x in pcm) / 32768
    rms = math.sqrt(sum(x * x for x in pcm) / len(pcm)) / 32768
    log = checked(run, ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true",
                        "-f", "null", "-"], timeout=15).stderr.decode(errors="replace")
    summary = log.rsplit("Summary:", 1)[-1]
    integrated = re.search(r"\bI:\s*(\S+)\s+LUFS", summary)
    true_peak = re.search(r"\bPeak:\s*(\S+)\s+dBFS", summary)
    if integrated is None or true_peak is None:
        raise RuntimeError("FFmpeg did not return EBU R128 integrated loudness and true peak")
    # Ignore FFmpeg's startup placeholders before it has a full 3-second window.
    short_term = [float(level) for time, level in re.findall(r"\bt:\s*(\S+).*?\bS:\s*(\S+)", log)
                  if float(time) >= 3 - 1 / RATE - 1e-6 and math.isfinite(float(level))]
    bands = {}
    for low, high in BANDS:
        band = filtered_samples(path, frames, f"between(f,{low},{high})", run)
        bands[f"{low}-{high}"] = db(math.sqrt(sum(x * x for x in band) / len(band)))
    tp = float(true_peak[1])
    return frames / RATE, {
        "lufs_integrated": float(integrated[1]) if rms and math.isfinite(float(integrated[1])) else None,
        "lufs_short_term_max": max(short_term) if rms and short_term else None,
        "true_peak_dbtp": tp if math.isfinite(tp) else None,
        "sample_peak_dbfs": db(peak), "rms_dbfs": db(rms), "crest_factor_db": db(peak / rms) if rms else None,
        "stereo_correlation": correlation(pcm),
        "sub_stereo_correlation": correlation(filtered_samples(path, frames, "lte(f,120)", run)),
        "bands_dbfs": bands,
    }


def _is_valid_bpm(bpm):
    return type(bpm) in (int, float) and 0 < bpm <= 60 * RATE / 4


def _validate_bpm(bpm):
    if bpm is not None and not _is_valid_bpm(bpm):
        raise ValueError("bpm must be positive and finite, with at least one sample per 16th note")


def _offset_frames(offset_s, name):
    if type(offset_s) not in (int, float) or not -2**48 / RATE < offset_s < 2**48 / RATE:
        raise ValueError(f"{name} must be a finite downbeat time in seconds within sample precision")
    return round(offset_s * RATE)


def _capture_window(seconds, bars, bpm, read_tempo):
    _validate_bpm(bpm)
    if bars is None:
        seconds = 4.0 if seconds is None else seconds
        if type(seconds) not in (int, float) or not 1 <= seconds <= 30:
            raise ValueError("seconds must be between 1 and 30")
        return seconds, bpm
    if seconds is not None or type(bars) is not int or not 1 <= bars <= 16:
        raise ValueError("Choose either seconds or bars (an integer between 1 and 16)")
    if bpm is None and read_tempo is not None:
        try:
            bpm = read_tempo()
        except (OSError, RuntimeError, ValueError, KeyError):
            pass  # The bridge is optional for a host-side capture.
    bpm = 120 if bpm is None else bpm
    _validate_bpm(bpm)
    return min(30, bars * 240 / bpm), bpm


def duration(seconds, bars, bpm, read_tempo):
    return _capture_window(seconds, bars, bpm, read_tempo)[0]


def _artifact_root(cache_dir):
    if cache_dir is not None:
        root = Path(cache_dir)
    else:
        cache_base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache").expanduser()
        root = cache_base / "ableton-mcp/captures"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _capture_options(target, artifacts, allow_system_mix):
    if type(allow_system_mix) is not bool:
        raise ValueError("allow_system_mix must be a boolean")
    if target is not None and not (type(target) is int and target > 0 or isinstance(target, str) and target.strip()):
        raise ValueError("target must be a PipeWire node name or positive ID")
    artifacts = [] if artifacts is None else artifacts
    if (not isinstance(artifacts, list) or len(artifacts) > 3
            or any(a not in ("wav", "spectrogram", "phrase_map") for a in artifacts)):
        raise ValueError("artifacts must be a list containing wav, spectrogram, and/or phrase_map")
    return artifacts


def capture_audio(seconds=None, bars=None, bpm=None, target=None, artifacts=None, allow_system_mix=False,
                  *, offset_s=None, read_tempo=None, read_transport=None, run=subprocess.run,
                  popen=subprocess.Popen, cache_dir=None, wait_for_downbeat: bool = False, sleep=time.sleep):
    if type(wait_for_downbeat) is not bool:
        raise ValueError("wait_for_downbeat must be a boolean")
    artifacts = _capture_options(target, artifacts, allow_system_mix)
    seconds, bpm = _capture_window(seconds, bars, bpm, read_tempo)
    delay = auto_offset = 0.0
    if (offset_s is None or wait_for_downbeat) and bpm and read_transport is not None:
        try:
            state = read_transport()
            if state and state.get("is_playing") and state.get("current_song_time") is not None:
                sig_num = max(1, int(state.get("signature_numerator") or 4))
                beats_to_bar = (sig_num - float(state["current_song_time"]) % sig_num) % sig_num
                if math.isfinite(beats_to_bar):
                    if wait_for_downbeat:
                        delay = min(3.0, beats_to_bar * 60.0 / bpm)
                    else:
                        if beats_to_bar < 0.01 or abs(beats_to_bar - sig_num) < 0.01:
                            beats_to_bar = 0.0
                        auto_offset = round(beats_to_bar * 60.0 / bpm, 4)
        except Exception:
            pass  # The transport is optional for a host-side capture.
    offset = _offset_frames(auto_offset if offset_s is None else offset_s, "offset_s")
    frames = max(1, round(RATE * seconds))
    grid = _phrase_grid(frames, bpm, offset)
    with tempfile.TemporaryDirectory(prefix="capture-") as tmp:
        wav = Path(tmp) / "capture.wav"
        if delay > 0:
            sleep(delay)
        name = record(wav, frames, target, allow_system_mix, run, popen)
        seconds, metrics = analyze(wav, run)
        paths = {}
        result = {"target": name, "duration_seconds": seconds, "sample_rate": RATE,
                  "downbeat_offset_s": round(offset / RATE, 4), "metrics": metrics, "artifacts": paths}
        files = {"wav": wav}
        if grid or "phrase_map" in artifacts:
            bass, width = _phrase_envelopes(wav, frames, run)
            if grid:
                result["phrase_summary"] = _phrase_summary(wav, frames, grid, bass, width, run)
            if "phrase_map" in artifacts:
                png = wav.with_name("phrase-map.png")
                _write_phrase_map(png, [("Capture", wav, frames, offset, bass, width)], bpm)
                files["phrase_map"] = png
        if "spectrogram" in artifacts:
            png = wav.with_suffix(".png")
            checked(run, ["ffmpeg", "-v", "error", "-i", str(wav), "-lavfi", "showspectrumpic=s=1024x512:legend=1",
                          "-frames:v", "1", "-update", "1", str(png)], timeout=20)
            files["spectrogram"] = png
        if artifacts:
            root, stamp = _artifact_root(cache_dir)
            for item in dict.fromkeys(artifacts):
                suffix = "-phrase-map.png" if item == "phrase_map" else files[item].suffix
                dest = root / (stamp + suffix)
                with files[item].open("rb") as source, dest.open("xb") as output:
                    shutil.copyfileobj(source, output)
                paths[item] = str(dest)
        return result


def audition_scene(
    scene_index: int,
    bars: int = 8,
    bpm: float | None = None,
    preroll_beats: float = 0.0,
    interrupt: bool = False,
    reference_path: str | None = None,
    artifacts: list[str] | None = None,
    target: str | int | None = None,
    allow_system_mix: bool = False,
    track_indices: list[int] | None = None,
    *,
    read_set_fn,
    play_scene_fn,
    stop_fn,
    meter_fn=None,
    capture_fn=None,
    compare_fn=None,
    sleep_fn=None,
) -> dict:
    """Launch, capture, and stop a scene before comparing it with a reference.

    The caller supplies Live operations (and any needed Set-generation guards).
    Callbacks raise on failure. Capture uses the normal 4/4 bar window and its
    30-second limit. If supplied, meter_fn(track_indices=...) samples after
    capture, while playback is still running. BPM controls timing, not Live's
    tempo. Preroll is a fixed wait, not confirmation of a quantized launch.
    """
    if type(scene_index) is not int or scene_index < 0:
        raise ValueError("scene_index must be a non-negative integer")
    if type(bars) is not int or not 1 <= bars <= 16:
        raise ValueError("bars must be an integer between 1 and 16")
    _validate_bpm(bpm)
    if type(preroll_beats) not in (int, float) or not 0 <= preroll_beats <= 16:
        raise ValueError("preroll_beats must be between 0 and 16")
    if type(interrupt) is not bool:
        raise ValueError("interrupt must be a boolean")
    if reference_path is not None and (not isinstance(reference_path, str) or not reference_path.strip()):
        raise ValueError("reference_path must be a non-empty string")
    if track_indices is not None and (not isinstance(track_indices, list) or len(track_indices) > 128
                                      or any(type(index) is not int or index < 0 for index in track_indices)):
        raise ValueError("track_indices must be a list of up to 128 non-negative integers")

    artifacts = list(dict.fromkeys(_capture_options(target, artifacts, allow_system_mix)))
    if reference_path is not None and "wav" not in artifacts:
        artifacts.append("wav")
    capture_fn = capture_audio if capture_fn is None else capture_fn
    compare_fn = compare_audio if compare_fn is None else compare_fn
    sleep_fn = time.sleep if sleep_fn is None else sleep_fn
    for name, callback in (("read_set_fn", read_set_fn), ("play_scene_fn", play_scene_fn),
                           ("stop_fn", stop_fn), ("capture_fn", capture_fn), ("compare_fn", compare_fn),
                           ("sleep_fn", sleep_fn), ("meter_fn", meter_fn)):
        if not callable(callback) and not (name == "meter_fn" and callback is None):
            raise ValueError(f"{name} must be callable")

    state = read_set_fn()
    result = {"scene_index": scene_index, "bars": bars}
    if state.get("is_playing") and not interrupt:
        return {"ok": False, "outcome": "already_playing", **result}

    scenes = state.get("scenes")
    if scenes is not None and scene_index >= len(scenes):
        raise ValueError("scene_index is out of range for the current Set")
    tracks = state.get("tracks")
    if meter_fn is not None and track_indices is not None and tracks is not None:
        if any(index >= len(tracks) for index in track_indices):
            raise ValueError("track_indices contains an index out of range for the current Set")
    if bpm is None:
        scene = scenes[scene_index] if scenes is not None else {}
        scene_tempo = scene.get("tempo") if scene.get("tempo_enabled") else None
        song_tempo = state.get("tempo")
        bpm = next(tempo for tempo in (scene_tempo, song_tempo, 120.0) if _is_valid_bpm(tempo))
    preroll_seconds = preroll_beats * 60.0 / bpm
    if not math.isfinite(preroll_seconds):
        raise ValueError("preroll_beats and bpm must give a finite preroll duration")

    # A launch can reach Live even if its callback raises (for example on a lost reply).
    try:
        play_scene_fn(scene_index)
        if preroll_seconds:
            sleep_fn(preroll_seconds)
        capture = capture_fn(bars=bars, bpm=bpm, target=target, artifacts=artifacts,
                             allow_system_mix=allow_system_mix)
        if meter_fn is not None:
            result["meters"] = meter_fn(track_indices=track_indices)
    finally:
        stop_fn()

    result.update(ok=True, bpm=bpm, capture=capture)
    if reference_path is not None:
        wav_path = capture.get("artifacts", {}).get("wav")
        if wav_path:
            result["comparison"] = compare_fn(wav_path, reference_path, bpm=bpm)
    return result


def _normalize_audio_to_wav(src_path, dest_wav, run):
    src = Path(src_path).expanduser().resolve()
    if not src.is_file():
        raise ValueError(f"Audio file does not exist: {src_path}")
    try:
        with wave.open(str(src), "rb") as stream:
            check_wav(stream)
        return src
    except (OSError, ValueError, wave.Error):
        checked(run, ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn",
                      "-ac", "2", "-ar", str(RATE), "-sample_fmt", "s16", str(dest_wav)], timeout=30)
        return dest_wav


_ENVELOPE_HOP = RATE // 200  # 5 ms; preserve transients without storing a per-sample prefix sum.
_SILENCE_POWER = 1e-6  # -60 dBFS
_RATIO_FLOOR = 1e-6  # Bound undefined ratios (e.g. completely anti-phase audio) at 60 dB.


def _phrase_grid(frames, bpm, offset):
    if bpm is None:
        return None
    if offset >= frames:
        raise ValueError("The downbeat offset must be before the end of the audio")
    step = min(2**52, 15 * RATE / bpm)
    # Round boundaries to samples; duration expressed in bars was likewise rounded.
    first = max(0, math.floor((-offset + .5) / (16 * step)))
    end = max(first + 1, math.ceil((frames - offset - .5) / (16 * step)))
    if end - first > 4096:
        raise ValueError("Phrase analysis is limited to 4096 bars; shorten the input or check bpm")
    return offset, step, first, end


class _BandEnergy:
    def __init__(self, wav, frames, low, high, run):
        self.frames = frames
        self.mid = [0.0]
        self.side = [0.0]
        self.peak = 0.0
        pcm = filtered_samples(wav, frames, f"between(f,{low},{high})", run)
        for start in range(0, frames, _ENVELOPE_HOP):
            stop = min(frames, start + _ENVELOPE_HOP)
            mid = side = 0.0
            for left, right in zip(pcm[2 * start:2 * stop:2], pcm[2 * start + 1:2 * stop:2]):
                mid += (left + right) ** 2
                side += (left - right) ** 2
            self.mid.append(self.mid[-1] + mid / 4)
            self.side.append(self.side[-1] + side / 4)
            self.peak = max(self.peak, (mid + side) / (4 * (stop - start)))

    def _at(self, prefix, frame):
        if frame >= self.frames:
            return prefix[-1]
        chunk = int(frame // _ENVELOPE_HOP)
        start = chunk * _ENVELOPE_HOP
        fraction = (frame - start) / min(_ENVELOPE_HOP, self.frames - start)
        return prefix[chunk] + fraction * (prefix[chunk + 1] - prefix[chunk])

    def mean(self, start, stop):
        start, stop = max(0, start), min(self.frames, stop)
        if stop <= start:
            return None
        return tuple(max(0.0, (self._at(p, stop) - self._at(p, start)) / (stop - start))
                     for p in (self.mid, self.side))

    def width(self, start, stop, *, require_side=False):
        energy = self.mean(start, stop)
        if energy is None or sum(energy) < max(_SILENCE_POWER, self.peak * 1e-4):
            return None
        mid, side = energy
        # A rise from an almost-mono baseline should not count quantization noise as a Side event.
        if require_side and side < _SILENCE_POWER:
            return None
        floor = max(mid, side) * _RATIO_FLOOR
        return 10 * math.log10(max(floor, side) / max(floor, mid))


def _phrase_envelopes(wav, frames, run):
    return _BandEnergy(wav, frames, 20, 140, run), _BandEnergy(wav, frames, 120, 2000, run)


def _mono_loss(energy):
    if energy is None or sum(energy) < _SILENCE_POWER:
        return 0.0
    mid, side = energy
    # Mean L/R power is Mid power plus Side power. Only Mid survives the fold.
    return round(-10 * math.log10(max(_RATIO_FLOOR, mid / (mid + side))), 2) if side else 0.0


def _sixteenth_label(slot):
    return f"{slot // 16 + 1}.{slot % 16 // 4 + 1}.{slot % 4 + 1}"


def _phrase_summary(wav, frames, grid, bass, width, run):
    offset, step, first, end = grid

    def bounds(slot, length):
        return round(offset + slot * step), round(offset + (slot + length) * step)

    pulses, gaps, body, turn = [], [], [], []
    slot_widths = []
    for bar in range(first, end):
        beat_bass = []
        for beat in range(4):
            slot = 16 * bar + 4 * beat
            start, stop = bounds(slot, 4)
            energy = bass.mean(start, stop)
            beat_bass.append(sum(energy) if energy is not None else None)
            beat_width = width.width(start, stop)
            if beat_width is not None:
                turnaround = beat >= 2 and ((bar + 1) % 2 == 0 or bar == end - 1)
                (turn if turnaround else body).append(beat_width)
        levels = [level for level in beat_bass if level is not None]
        typical = median(levels) if levels else 0.0
        if typical >= _SILENCE_POWER:
            gaps.extend(f"{bar + 1}.{beat + 1}" for beat, level in enumerate(beat_bass)
                        if level is not None and level <= typical * 10**(-12 / 10))
        pulse = []
        for slot in range(16 * bar, 16 * (bar + 1)):
            start, stop = bounds(slot, 1)
            pulse.append(sum(bass.mean(start, stop) or (0, 0)))
            slot_widths.append(width.width(start, stop, require_side=True))
        pulses.append(pulse)

    # One relative scale for the whole phrase, rather than normalizing each bar independently.
    peak = max(map(max, pulses))
    medium, strong = max(_SILENCE_POWER, peak * 10**(-24 / 10)), peak * 10**(-6 / 10)
    body_db = median(body) if body else None
    events = []
    start = None
    for slot, value in enumerate([*slot_widths, None], first * 16):
        if value is not None and body_db is not None and value >= body_db + 4:
            if start is None:
                start = slot
        elif start is not None:
            events.append(f"{_sixteenth_label(start)}-{_sixteenth_label(slot - 1)}")
            start = None
    summary = {
        "bars": end - first,
        "bass_pulse": ["".join("." if p < medium else "X" if p >= strong else "x" for p in pulse)
                       for pulse in pulses],
        "width_body_db": round(body_db, 2) if body_db is not None else None,
        "width_turn_db": round(sorted(turn)[math.ceil(.75 * len(turn)) - 1], 2) if turn else None,
        "side_events": events,
        "bass_gaps": gaps,
        "mono_loss_db": {name: _mono_loss(_BandEnergy(wav, frames, low, high, run).mean(offset, frames))
                         for name, low, high in (("sub", 20, 100), ("bass", 100, 300))},
    }
    if first:
        summary["first_bar"] = first + 1
    return summary


def _phrase_differences(target, reference):
    differences = []
    t_bars, r_bars = target["bars"], reference["bars"]
    t_first, r_first = target.get("first_bar", 1), reference.get("first_bar", 1)
    if (t_first, t_bars) != (r_first, r_bars):
        differences.append(f"Candidate covers bars {t_first}-{t_first + t_bars - 1}; "
                           f"reference covers {r_first}-{r_first + r_bars - 1}.")
    start, stop = max(t_first, r_first), min(t_first + t_bars, r_first + r_bars)
    changed = [b for b in range(start, stop)
               if target["bass_pulse"][b - t_first] != reference["bass_pulse"][b - r_first]]
    if changed:
        differences.append(f"Bass pulse differs in {len(changed)} of {stop - start} shared bars (first: bar {changed[0]}).")
    for key, name in (("width_body_db", "Body"), ("width_turn_db", "Turnaround")):
        t_db, r_db = target[key], reference[key]
        if t_db is not None and r_db is not None and abs(t_db - r_db) >= 1:
            direction = "wider" if t_db > r_db else "narrower"
            differences.append(f"{name} is {abs(t_db - r_db):.1f} dB {direction} in the candidate.")
        elif (t_db is None) != (r_db is None):
            absent = "candidate" if t_db is None else "reference"
            differences.append(f"{name} width is unavailable in the {absent} (no active beats).")
    for key, name in (("side_events", "Side rises"), ("bass_gaps", "Bass gaps")):
        t_pos, r_pos = target[key], reference[key]
        if t_pos != r_pos:
            differences.append(f"{name}: {len(t_pos)} in candidate, {len(r_pos)} in reference; "
                               f"first: {t_pos[0] if t_pos else 'none'} vs {r_pos[0] if r_pos else 'none'}.")
    return differences[:5]


_FFT_SIZE = 4096


@lru_cache(maxsize=1)
def _fft_plan():
    bits = _FFT_SIZE.bit_length() - 1
    order = [int(f"{i:0{bits}b}"[::-1], 2) for i in range(_FFT_SIZE)]
    window = [(1 - math.cos(math.tau * i / _FFT_SIZE)) / 2 for i in order]
    stages = []
    for power in range(1, bits + 1):
        size = 2**power
        stages.append([complex(math.cos(-math.tau * j / size), math.sin(-math.tau * j / size))
                       for j in range(size // 2)])
    return order, window, stages


def _mid_side_spectrum(pcm, center):
    order, window, stages = _fft_plan()
    start = center - _FFT_SIZE // 2
    signal = [0j] * _FFT_SIZE
    for j, i in enumerate(order):
        k = 2 * (start + i)
        if 0 <= k < len(pcm):
            left, right = pcm[k], pcm[k + 1]
            signal[j] = complex(left + right, left - right) * (window[j] / 65536)
    # Two real transforms packed into a single complex FFT; zero pad beyond the audio.
    for roots in stages:
        half = len(roots)
        for start in range(0, _FFT_SIZE, 2 * half):
            for j, root in enumerate(roots, start):
                a, b = signal[j], signal[j + half] * root
                signal[j], signal[j + half] = a + b, a - b
    mid, side = [0.0], [0.0]
    for k in range(1, _FFT_SIZE // 2):
        a, b = signal[k], signal[-k].conjugate()
        # Scale to sinusoid peak amplitude: Hann coherent gain and the one-sided spectrum.
        mid.append(abs(a + b) * (2 / _FFT_SIZE))
        side.append(abs(a - b) * (2 / _FFT_SIZE))
    return mid, side


# Tiny 3x5 label font for plots, independent of host fonts or Python image packages.
_GLYPHS = dict(zip("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ.-+/: ", (
    "75557", "26227", "71747", "71717", "55711", "74717", "74757", "71111", "75757", "75717",
    "25755", "65656", "34443", "65556", "74647", "74644", "34553", "55755", "72227", "11152",
    "55655", "44447", "57755", "57775", "25552", "65644", "25573", "65655", "34716", "72222",
    "55557", "55552", "55775", "55255", "55222", "71247", "00002", "00700", "02720", "11244",
    "02020", "00000",
)))


def _png_chunk(tag, data):
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data))


def _write_phrase_map(path, panels, bpm):
    width, panel_h = 1280, 420 if len(panels) == 1 else 400
    height = len(panels) * panel_h
    paper, ink, cyan, magenta = b"\x0e\x13\x20", b"\xc9\xd7\xe6", b"\x44\xe8\xff", b"\xff\x55\xc8"
    image = bytearray(paper * (width * height))

    def rect(x, y, w, h, color):
        row = color * w
        for line in range(y, y + h):
            pos = 3 * (line * width + x)
            image[pos:pos + 3 * w] = row

    def text(x, y, label, color=ink):
        for letter in label.upper():
            for row, bits in enumerate(_GLYPHS[letter]):
                for col, mask in enumerate((4, 2, 1)):
                    if int(bits) & mask:
                        rect(x + col * 2, y + row * 2, 2, 2, color)
            x += 8

    x0, plot_w = 112, 1142
    low, high = 30, 12000
    # Both panels use the same horizontal timeline relative to their respective downbeats.
    # For paired comparisons, crop to the shorter clip so both panels fill the full width 1:1.
    left = min(-p[3] for p in panels)
    right = min(p[2] - p[3] for p in panels) if len(panels) > 1 else max(p[2] - p[3] for p in panels)
    if right <= left:
        right = max(p[2] - p[3] for p in panels)
    span = (right - left) / plot_w
    spec_h = panel_h - 154

    def hz(frac):
        return high * (low / high)**frac

    bin_ranges = [(max(1, round(hz((y + 1) / spec_h) * _FFT_SIZE / RATE)),
                   round(hz(y / spec_h) * _FFT_SIZE / RATE) + 1) for y in range(spec_h)]

    def level(amplitude):
        return max(0.0, min(1.0, (20 * math.log10(max(1e-8, amplitude)) + 85) / 65))

    for panel, (name, wav, frames, offset, bass, width_band) in enumerate(panels):
        top = panel * panel_h
        spec_y = top + 58
        bass_y, width_y = spec_y + spec_h + 9, spec_y + spec_h + 45
        strip_h = 26
        text(16, top + 13, name)
        text(x0, top + 13, "CYAN: MID", cyan)
        text(x0 + 104, top + 13, "MAGENTA: SIDE", magenta)
        text(x0 + 240, top + 13, "-85 TO -20 DBFS")
        text(x0 + 416, top + 13, f"{bpm:g} BPM / DOWNBEAT {offset / RATE:+.3f} S" if bpm else "NO BPM GRID")
        for freq in (30, 100, 300, 1000, 3000, 12000):
            y = spec_y + round(math.log(high / freq) / math.log(high / low) * (spec_h - 1))
            text(50, y - 4, f"{freq}")
            rect(x0 - 6, y, 5, 1, ink)
        text(16, spec_y - 18, "HZ")
        text(16, bass_y + 2, "BASS PULSE", cyan)
        text(16, bass_y + 15, "20-140 HZ")
        text(16, width_y + 2, "SIDE-MID", magenta)
        text(16, width_y + 15, "120-2000 HZ")
        text(x0, width_y + 33, "BASS: -70 TO 0 DBFS / WIDTH: -36 TO +36 DB")
        rect(x0, spec_y, plot_w, spec_h, b"\x08\x0a\x13")
        for y in (bass_y, width_y):
            rect(x0, y, plot_w, strip_h, b"\x17\x20\x32")
        rect(x0, width_y + strip_h // 2, plot_w, 1, b"\x42\x48\x5d")

        with wave.open(str(wav), "rb") as stream:
            check_wav(stream, frames)
            pcm = samples(stream.readframes(frames), "h")
        # Cap FFT count at screen resolution; short clips reuse each transform over multiple pixels.
        stride = max(2, min(plot_w, round(RATE * .025 / span)))
        clip_left = max(0, round((-offset - left) / span))
        clip_right = min(plot_w, round((frames - offset - left) / span))
        for x in range(clip_left, clip_right, stride):
            w = min(stride, clip_right - x)
            center = min(frames - 1, max(0, round(left + (x + w / 2) * span + offset)))
            mid, side = _mid_side_spectrum(pcm, center)
            for y, (lo, hi) in enumerate(bin_ranges, spec_y):
                m, s = level(max(mid[lo:hi])), level(max(side[lo:hi]))
                color = bytes((8 + round(242 * s), 10 + round(225 * m), 19 + round(236 * max(m, s))))
                rect(x0 + x, y, w, 1, color)

        if bpm is not None:
            beat_frames = min(2**54, 60 * RATE / bpm)
            # If zoomed out, omit sub-pixel beats and thin out the bar lines/labels.
            tick_stride = 1 if beat_frames / span >= 3 else 4 * max(1, math.ceil(3 * span / (4 * beat_frames)))
            first_tick = math.ceil(-offset / (beat_frames * tick_stride)) * tick_stride
            last_tick = math.floor((frames - offset - .5) / beat_frames)
            next_label = -1
            for beat in range(first_tick, last_tick + 1, tick_stride):
                x = round((beat * beat_frames - left) / span)
                if not 0 <= x < plot_w:
                    continue
                bar = beat % 4 == 0
                for y in range(spec_y, width_y + strip_h):
                    # Blend over the spectrogram instead of hiding its colors.
                    if bar or y % 4 < 2:
                        k = 3 * (y * width + x0 + x)
                        for c in range(3):
                            v = image[k + c]
                            image[k + c] = v + (255 - v) // (3 if bar else 6)
                if beat >= 0 and bar and x >= next_label:
                    label = str(beat // 4 + 1)
                    if x + 8 * len(label) <= plot_w:
                        text(x0 + x, spec_y - 16, label)
                        next_label = x + 8 * len(label) + 12

        prev = [None, None]
        for x in range(clip_left, clip_right):
            start = left + x * span + offset
            energy = bass.mean(start, start + span)
            bass_db = 10 * math.log10(max(1e-7, sum(energy))) if energy is not None else None
            width_db = width_band.width(start, start + span)
            for i, (value, low_db, high_db, y0, color) in enumerate((
                    (bass_db, -70, 0, bass_y, cyan), (width_db, -36, 36, width_y, magenta))):
                if value is None:
                    prev[i] = None
                    continue
                y = y0 + round((1 - max(0, min(1, (value - low_db) / (high_db - low_db)))) * (strip_h - 1))
                prior = y if prev[i] is None else prev[i]
                rect(x0 + x, min(y, prior), 1, abs(y - prior) + 1, color)
                prev[i] = y

    stride = width * 3
    raw = b"".join(b"\0" + image[i:i + stride] for i in range(0, len(image), stride))
    png = b"\x89PNG\r\n\x1a\n"
    png += _png_chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0))
    png += _png_chunk(b"IDAT", zlib.compress(raw)) + _png_chunk(b"IEND", b"")
    with path.open("xb") as stream:
        stream.write(png)


def _low_end_groove_grid(wav_path, bpm, run):
    raw = checked(run, ["ffmpeg", "-v", "error", "-i", str(wav_path), "-ac", "1", "-ar", "1000",
                        "-af", "lowpass=f=140", "-f", "s16le", "-"], timeout=15).stdout
    xs = samples(raw, "h")
    if len(xs) < 20:
        return None
    env = [math.sqrt(sum(xs[i + j] * xs[i + j] for j in range(10)) / 10) for i in range(0, len(xs) - 10, 10)]
    step_frames = (60.0 / bpm * 100.0) / 4.0
    grid = [0.0] * 16
    counts = [0] * 16
    for idx, val in enumerate(env):
        slot = int(round(idx / step_frames)) % 16
        grid[slot] += val
        counts[slot] += 1
    avg = [g / max(1, c) for g, c in zip(grid, counts)]
    peak = max(avg) or 1.0
    return [round(v / peak, 3) for v in avg]


def _pearson(a, b):
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return None
    return round(max(-1.0, min(1.0, sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb))), 4)


_COMPARE_BAND_LABELS = {
    "20-60": "Sub (20-60 Hz)",
    "60-120": "Bass (60-120 Hz)",
    "120-350": "Low-mid (120-350 Hz)",
    "350-2000": "Mid (350-2000 Hz)",
    "2000-6000": "Presence (2000-6000 Hz)",
    "6000-20000": "Air (6000-20000 Hz)",
}


def _flatten_mix_metrics(report):
    loudness = report["loudness"]
    stereo = report["stereo"]
    spectral = report["spectral"]
    dynamics = report["dynamics"]
    return {
        "lufs_integrated": loudness["lufs_integrated"],
        "lufs_short_term_max": loudness["lufs_short_term_max"],
        "lra": loudness["lra"],
        "true_peak_dbtp": loudness["true_peak_dbtp"],
        "sample_peak_dbfs": loudness["sample_peak_dbfs"],
        "rms_dbfs": loudness["rms_dbfs"],
        "crest_factor_db": loudness["crest_db"],
        "transient_spikiness": loudness["transient_spikiness"],
        "stereo_correlation": stereo["correlation"],
        "sub_stereo_correlation": stereo["sub_correlation_140hz"],
        "low_end_side_db": stereo["sub_side_ratio_db"],
        "mid_side_ratio_db": stereo["mid_side_ratio_db"],
        "mono_drop_db": stereo["mono_drop_db"],
        "bands_dbfs": spectral["bands_dbfs"],
        "mud_200_400_db": spectral["mud_200_400_db"],
        "harsh_2k5_5k_db": spectral["harsh_2k5_5k_db"],
        "spectral_tilt_db_per_oct": spectral["spectral_tilt_db_per_oct"],
        "negative_space_ratio": dynamics["negative_space_ratio"],
    }


def _compare_summary(target_m, ref_m, deltas):
    verdicts = []
    lufs_d = deltas["lufs_delta_db"]
    if lufs_d is not None and abs(lufs_d) >= 0.5:
        direction = "louder" if lufs_d > 0 else "quieter"
        verdicts.append(
            f"Candidate is {abs(lufs_d):.1f} dB {direction} than reference "
            f"({target_m['lufs_integrated']:.1f} vs {ref_m['lufs_integrated']:.1f} LUFS)."
        )

    tp_d = deltas["true_peak_delta_db"]
    if tp_d is not None and abs(tp_d) >= 0.5:
        if tp_d > 0:
            verdicts.append(
                f"Candidate true peak is {abs(tp_d):.1f} dB hotter "
                f"({target_m['true_peak_dbtp']:.1f} vs {ref_m['true_peak_dbtp']:.1f} dBTP)."
            )
        else:
            verdicts.append(
                f"Candidate has {abs(tp_d):.1f} dB more true-peak headroom "
                f"({target_m['true_peak_dbtp']:.1f} vs {ref_m['true_peak_dbtp']:.1f} dBTP)."
            )

    crest_d = deltas["crest_delta_db"]
    if crest_d is not None and abs(crest_d) >= 1.0:
        character = "more dynamic / punchier" if crest_d > 0 else "more compressed / denser"
        verdicts.append(f"Candidate is {character} (crest {crest_d:+.1f} dB).")

    use_matched = lufs_d is not None
    spectral_deltas = deltas["loudness_matched_bands_db"] if use_matched else deltas["raw_bands_db"]
    all_band_levels = [
        lvl for m in (target_m, ref_m) for lvl in m["bands_dbfs"].values() if lvl is not None
    ]
    band_floor = max(-60.0, max(all_band_levels, default=-60.0) - 40.0)
    notable_bands = []
    for band, val in spectral_deltas.items():
        if val is None or abs(val) < 2.0:
            continue
        t_lvl, r_lvl = target_m["bands_dbfs"].get(band), ref_m["bands_dbfs"].get(band)
        strongest_in_band = max((x for x in (t_lvl, r_lvl) if x is not None), default=-math.inf)
        if strongest_in_band < band_floor:
            continue
        notable_bands.append((band, val))
    notable_bands.sort(key=lambda item: abs(item[1]), reverse=True)
    suffix = " (loudness-matched)" if use_matched else ""
    for band, val in notable_bands[:3]:
        label = _COMPARE_BAND_LABELS.get(band, f"{band} Hz")
        tone_word = "heavier" if val > 0 else "lighter"
        verdicts.append(f"{label} is {abs(val):.1f} dB {tone_word} than reference{suffix}.")

    low_side_d = deltas["low_end_side_delta_db"]
    t_low_side, r_low_side = target_m["low_end_side_db"], ref_m["low_end_side_db"]
    if (low_side_d is not None and abs(low_side_d) >= 3.0
            and max(t_low_side, r_low_side) > -30.0):
        if low_side_d < 0:
            verdicts.append(f"Candidate has tighter mono low-end (sub side {low_side_d:+.1f} dB).")
        else:
            verdicts.append(f"Candidate has wider stereo low-end (sub side {low_side_d:+.1f} dB).")

    corr_d = deltas["stereo_correlation_delta"]
    if corr_d is not None and abs(corr_d) >= 0.15:
        width_word = "wider" if corr_d < 0 else "narrower / more mono"
        verdicts.append(f"Candidate is {width_word} overall (stereo correlation {corr_d:+.2f}).")

    dur_d = deltas["duration_delta_s"]
    if dur_d is not None and abs(dur_d) >= 0.5:
        length_word = "longer" if dur_d > 0 else "shorter"
        verdicts.append(f"Candidate is {abs(dur_d):.2f} s {length_word} than reference.")

    if not verdicts:
        verdicts.append("Candidate closely matches reference across loudness, dynamics, stereo, and spectral balance.")
    return verdicts


def compare_audio(target_path=None, reference_path=None, bpm=None, *, candidate_path=None,
                  target_offset_s=0.0, reference_offset_s=0.0, phrase_map=False,
                  run=None, cache_dir=None):
    """A/B compare a candidate audio file against a reference file (candidate - reference)."""
    if target_path is not None and candidate_path is not None:
        raise ValueError("Pass either target_path or candidate_path, not both")
    candidate = candidate_path if candidate_path is not None else target_path
    if not isinstance(candidate, str) or not candidate.strip():
        raise ValueError("target_path (or candidate_path) must be a non-empty string")
    if not isinstance(reference_path, str) or not reference_path.strip():
        raise ValueError("reference_path must be a non-empty string")
    _validate_bpm(bpm)
    target_offset = _offset_frames(target_offset_s, "target_offset_s")
    ref_offset = _offset_frames(reference_offset_s, "reference_offset_s")
    if type(phrase_map) is not bool:
        raise ValueError("phrase_map must be a boolean")

    resolved_paths = {}
    for label, raw_path in (("candidate", candidate), ("reference", reference_path)):
        try:
            resolved = Path(raw_path).expanduser().resolve()
            if not resolved.is_file():
                raise ValueError
        except (TypeError, ValueError, OSError, RuntimeError) as exc:
            raise ValueError(f"Not an existing {label} audio file: {raw_path!r}") from exc
        resolved_paths[label] = resolved

    from .mix_analysis import analyze_audio

    target_report = analyze_audio(resolved_paths["candidate"], run=run)
    ref_report = analyze_audio(resolved_paths["reference"], run=run)
    target_dur = target_report["duration_s"]
    ref_dur = ref_report["duration_s"]
    target_m = _flatten_mix_metrics(target_report)
    ref_m = _flatten_mix_metrics(ref_report)

    def diff(a, b, digits=3):
        return round(a - b, digits) if (a is not None and b is not None) else None

    lufs_delta = diff(target_m["lufs_integrated"], ref_m["lufs_integrated"])
    true_peak_delta = diff(target_m["true_peak_dbtp"], ref_m["true_peak_dbtp"])
    crest_delta = diff(target_m["crest_factor_db"], ref_m["crest_factor_db"])
    stereo_corr_delta = diff(target_m["stereo_correlation"], ref_m["stereo_correlation"])
    sub_corr_delta = diff(target_m["sub_stereo_correlation"], ref_m["sub_stereo_correlation"])
    low_end_side_delta = diff(target_m["low_end_side_db"], ref_m["low_end_side_db"])
    duration_delta = diff(target_dur, ref_dur, digits=4)

    band_deltas = {}
    matched_band_deltas = {}
    for band in target_m["bands_dbfs"]:
        raw_d = diff(target_m["bands_dbfs"][band], ref_m["bands_dbfs"][band])
        band_deltas[band] = raw_d
        matched_band_deltas[band] = (
            round(raw_d - lufs_delta, 3) if (raw_d is not None and lufs_delta is not None) else None
        )

    deltas = {
        "lufs_integrated": lufs_delta,
        "lufs_delta_db": lufs_delta,
        "true_peak_delta_db": true_peak_delta,
        "crest_factor_db": crest_delta,
        "crest_delta_db": crest_delta,
        "stereo_correlation": stereo_corr_delta,
        "stereo_correlation_delta": stereo_corr_delta,
        "sub_stereo_correlation": sub_corr_delta,
        "low_end_side_delta_db": low_end_side_delta,
        "duration_delta_s": duration_delta,
        "raw_bands_db": band_deltas,
        "loudness_matched_bands_db": matched_band_deltas,
    }

    result = {
        "target_path": str(resolved_paths["candidate"]),
        "candidate_path": str(resolved_paths["candidate"]),
        "reference_path": str(resolved_paths["reference"]),
        "target_duration_seconds": target_dur,
        "reference_duration_seconds": ref_dur,
        "target": target_m,
        "reference": ref_m,
        "deltas": deltas,
        "summary": _compare_summary(target_m, ref_m, deltas),
    }

    if bpm is not None or phrase_map:
        runner = subprocess.run if run is None else run
        with tempfile.TemporaryDirectory(prefix="compare-") as tmp:
            tmp_dir = Path(tmp)
            target_wav = _normalize_audio_to_wav(resolved_paths["candidate"], tmp_dir / "target.wav", runner)
            ref_wav = _normalize_audio_to_wav(resolved_paths["reference"], tmp_dir / "ref.wav", runner)
            if bpm is not None:
                t_grid = _low_end_groove_grid(target_wav, bpm, runner)
                r_grid = _low_end_groove_grid(ref_wav, bpm, runner)
                result["groove"] = {
                    "bpm": bpm,
                    "target_grid_16th": t_grid,
                    "reference_grid_16th": r_grid,
                    "correlation": _pearson(t_grid, r_grid) if (t_grid and r_grid) else None,
                }
            panels = []
            summaries = {}
            for key, label, wav, seconds, offset in (
                    ("reference", "Reference", ref_wav, ref_dur, ref_offset),
                    ("target", "Candidate", target_wav, target_dur, target_offset)):
                frames = round(seconds * RATE)
                grid = _phrase_grid(frames, bpm, offset)
                bass, width = _phrase_envelopes(wav, frames, runner)
                panels.append((label, wav, frames, offset, bass, width))
                if grid:
                    summaries[key] = _phrase_summary(wav, frames, grid, bass, width, runner)
            if summaries:
                summaries["differences"] = _phrase_differences(summaries["target"], summaries["reference"])
                result["phrase_summary"] = summaries
            if phrase_map:
                png = tmp_dir / "phrase-map.png"
                _write_phrase_map(png, panels, bpm)
                root, stamp = _artifact_root(cache_dir)
                dest = root / (stamp + "-compare-phrase-map.png")
                with png.open("rb") as source, dest.open("xb") as output:
                    shutil.copyfileobj(source, output)
                result["artifacts"] = {"phrase_map": str(dest)}
    return result
