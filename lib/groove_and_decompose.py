"""Offline groove measurements and frequency-band decomposition using FFmpeg."""

import math
import shutil
import subprocess
import sys
import tempfile
from array import array
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path
from statistics import median

_RATE = 48_000
_HOP = _RATE // 200  # 5 ms
_HOP_S = _HOP / _RATE
_BANDS = ("sub", "low_mid", "mid", "air")
_STEM_KEYS = ("sub", "low_mid", "mid_band", "air", "mid", "side")
_INPUT = "[0:a:0]aresample=48000,aformat=channel_layouts=stereo"


@contextmanager
def _pcm(path, graph, bands, outputs=()):
    """Read bounded chunks of interleaved float32, two channels per band."""
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"Audio file does not exist: {path}")
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", "-i", str(source),
               "-filter_complex", graph, "-map", "[pcm]", "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"]
    for label, dest in outputs:
        command += ["-map", f"[{label}]", "-c:a", "pcm_f32le", "-f", "wav", str(dest)]
    frame_bytes = 8 * bands
    # Spool diagnostics rather than blocking FFmpeg on a full stderr pipe.
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
        except FileNotFoundError as exc:
            raise RuntimeError("FFmpeg is required for audio analysis and was not found on PATH") from exc

        def chunks():
            while raw := process.stdout.read(frame_bytes * _HOP * 32):
                if len(raw) % frame_bytes:
                    raise RuntimeError("FFmpeg returned an incomplete audio frame")
                values = array("f", raw)
                if sys.byteorder != "little":
                    values.byteswap()
                yield values

        try:
            yield chunks()
            if process.wait():
                errors.seek(0)
                detail = errors.read(4096).decode(errors="replace").strip()
                raise RuntimeError(f"FFmpeg failed to analyze audio: {detail or process.returncode}")
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()
            process.wait()


def _merge(labels):
    return "".join(f"[{label}]" for label in labels) + f"amerge=inputs={len(labels)}[pcm]"


def _groove_envelopes(path):
    graph = [_INPUT + ",asplit=2[in0][in1]"]
    # Linear-phase bands avoid different timing shifts for kick and percussion.
    # Trim the 50 ms filter delay and the extra 50 ms of flushed audio.
    for i, (low, high) in enumerate(((20, 160), (160, 8000))):
        graph.append(f"[in{i}]firequalizer=gain='if(between(f,{low},{high}),0,-120)':delay=0.05:accuracy=4,"
                     f"atrim=start_sample={_RATE // 20}[b{i}]")
    graph.append(_merge(("b0", "b1")))
    envelopes = ([], [])
    frames = 0
    with _pcm(path, ";".join(graph), 2) as chunks:
        for chunk in chunks:
            for start in range(0, len(chunk), 4 * _HOP):
                stop = min(len(chunk), start + 4 * _HOP)
                size = (stop - start) // 4
                if size != _HOP:
                    # Ignore a partial RMS window; also remove the FIR tail below.
                    frames += size
                    break
                for i, env in enumerate(envelopes):
                    power = sum(x * x for channel in (2 * i, 2 * i + 1)
                                for x in chunk[start + channel:stop:4]) / (2 * size)
                    if not math.isfinite(power):
                        raise ValueError("Audio contains non-finite samples")
                    env.append(math.sqrt(power))
                frames += size
    frames -= _RATE // 20
    if frames <= 0:
        raise ValueError("Audio does not contain any samples")
    return tuple(env[:frames // _HOP] for env in envelopes), frames


def _pick_onsets(env, step, *, low_band=False):
    if not env:
        return []
    # RMS rise, not RMS alone: long bass notes should not fill every step.
    rise = [max(0.0, level - prev) for level, prev in zip(env, [0.0, *env[:-1]])]
    threshold = max(1e-7, 0.07 * max(rise))
    peaks = [i for i, value in enumerate(rise) if value >= threshold
             and (i == 0 or value > rise[i - 1]) and (i == len(rise) - 1 or value >= rise[i + 1])]
    if low_band:
        # A low-frequency waveform can make consecutive 5 ms RMS windows
        # oscillate even at constant level. Require a rise across a 25 ms
        # window as well, but keep the 5 ms peak for the onset timestamp.
        def new_attack(i):
            before = sum(env[max(0, i - 5):i]) / 5
            after = env[i:i + 5]
            return before < 0.85 * sum(after) / len(after)

        peaks = [i for i in peaks if new_attack(i)]
    # Suppress weaker neighbors while allowing the short half of a swung pair.
    radius = max(0, round(min(0.065, step * 0.54) / _HOP_S) - 1)
    blocked = bytearray(len(rise))
    onsets = []
    for i in sorted(peaks, key=rise.__getitem__, reverse=True):
        if blocked[i]:
            continue
        start, stop = max(0, i - radius), min(len(rise), i + radius + 1)
        blocked[start:stop] = b"\x01" * (stop - start)
        frac = 0.0
        if 0 < i < len(rise) - 1:
            before, after = rise[i - 1], rise[i + 1]
            frac = 0.5 * (after - before) / (2 * rise[i] - before - after)
        onsets.append(((i + frac) * _HOP_S, rise[i] ** 2))
    return sorted(onsets)


def _without_bleed(onsets, other):
    """Suppress very weak simultaneous detections of an attack in both bands."""
    times = [time for time, _ in other]
    for time, power in onsets:
        start = bisect_left(times, time - 2 * _HOP_S)
        stop = bisect_right(times, time + 2 * _HOP_S)
        # About -24 dB in onset energy relative to the other band.
        if not any(power < 0.004 * other[i][1] for i in range(start, stop)):
            yield time, power


def _swing_delays(events):
    slots = defaultdict(list)
    for slot, residual, _ in events:
        slots[slot].append(residual)
    timing = {slot: median(residuals) for slot, residuals in slots.items()}
    # Compare adjacent positions within the same eighth when possible, so a
    # consistent timing offset in this band is not mistaken for swing.
    paired = [residual - timing[slot - 1] for slot, residual in timing.items() if slot % 2 and slot - 1 in timing]
    if paired:
        return paired
    odd = [residual for slot, residual in timing.items() if slot % 2]
    even = [residual for slot, residual in timing.items() if not slot % 2]
    baseline = median(even) if even else 0.0
    return [residual - baseline for residual in odd]


def _rounded_median(values, scale):
    return round(median(values) * scale, 3) if values else None


def analyze_groove(path, *, bpm, offset_s=0.0):
    """Measure onsets against a fixed 4/4 grid whose first downbeat is offset_s.

    Results are JSON-ready. Swing compares the second sixteenth in each
    eighth-note pair with its grid position, favoring mid/high evidence. Pocket
    is the median signed residual to the straight grid, in ms. An unmeasurable
    swing or pocket is None. Step density is peak-normalized detected onset
    energy; both kick scores use detected low-band onset energy/coverage, not
    the sustained tails of kicks. Bars include partial bars, but not pre-roll.
    """
    if type(bpm) not in (int, float) or not 0 < bpm <= 15 / _HOP_S:
        raise ValueError("bpm must be positive and allow at least 5 ms per sixteenth note")
    step = 15 / bpm
    if not math.isfinite(step * 16):
        raise ValueError("bpm is too small to form a finite bar")
    if type(offset_s) not in (int, float) or not -2**48 / _RATE < offset_s < 2**48 / _RATE:
        raise ValueError("offset_s must be a finite downbeat time within sample precision")
    (low, mid_high), frames = _groove_envelopes(path)
    duration = frames / _RATE
    if offset_s >= duration:
        raise ValueError("offset_s must be before the end of the audio")
    # Subtract half a sample at EOF so a bar rounded to the nearest sample
    # doesn't create a spurious extra bar or place an extra beat outside it.
    end = (duration - offset_s - 0.5 / _RATE) / step
    start = -offset_s / step
    first_slot, stop_slot = max(0, math.ceil(start)), max(1, math.ceil(end))
    bars = max(1, math.ceil(end / 16) - max(0, math.floor(start / 16)))

    def quantize(onsets):
        events = []
        for time, power in onsets:
            position = (time - offset_s) / step
            slot = math.floor(position + 0.5)
            if first_slot <= slot < stop_slot:
                events.append((slot, (position - slot) * step, power))
        return events

    low_picks, high_picks = _pick_onsets(low, step, low_band=True), _pick_onsets(mid_high, step)
    low = quantize(_without_bleed(low_picks, high_picks))
    mid_high = quantize(_without_bleed(high_picks, low_picks))
    swing = _swing_delays(mid_high) or _swing_delays(low)
    # Swing is the duration of the first sixteenth as a fraction of an eighth.
    swing_pct = round(min(100.0, max(0.0, 50 + 50 * median(swing) / step)), 3) if swing else None
    density = [0.0] * 16
    for slot, _, power in [*low, *mid_high]:
        density[slot % 16] += power
    peak = max(density) or 1.0
    offbeat = sum(power for slot, _, power in low if slot % 4)
    low_total = sum(power for _, _, power in low)
    offbeat_ratio = offbeat / low_total if low_total else 0.0
    beats_hit = len({slot for slot, _, _ in low if slot % 4 == 0})
    beats_available = (stop_slot + 3) // 4 - (first_slot + 3) // 4
    return {
        "swing_ratio_pct": swing_pct,
        "pocket_offset_ms": _rounded_median([residual for _, residual, _ in mid_high], 1000),
        "low_pocket_offset_ms": _rounded_median([residual for _, residual, _ in low], 1000),
        "step_density_16": [round(value / peak, 4) for value in density],
        "offbeat_kick_ratio": round(offbeat_ratio, 4),
        "monotony_score": round(beats_hit / beats_available * (1 - offbeat_ratio), 4) if beats_available > 0 else 0.0,
        "onset_count_low": len(low),
        "onset_count_mid_high": len(mid_high),
        "bars_analyzed": bars,
    }


class _PeakPower:
    """Peak sliding mean square, sampled at the RMS-envelope hop size."""

    def __init__(self, hops):
        self.hops = hops
        self.window = deque()
        self.energy = 0.0
        self.frames = 0
        self.peak = 0.0

    def add(self, energy, frames):
        self.window.append((energy, frames))
        self.energy += energy
        self.frames += frames
        if len(self.window) > self.hops:
            old_energy, old_frames = self.window.popleft()
            self.energy -= old_energy
            self.frames -= old_frames
        if len(self.window) == self.hops:
            self.peak = max(self.peak, self.energy / self.frames)

    def value(self):
        return self.peak if len(self.window) == self.hops else self.energy / self.frames


def _power_db(power):
    return 10 * math.log10(power) if power > 0 else None


class _BandStats:
    def __init__(self):
        self.left = self.right = self.ll = self.rr = self.lr = self.peak = 0.0
        self.fast = _PeakPower(2)
        self.slow = _PeakPower(30)

    def add(self, left, right):
        ll = rr = lr = 0.0
        for x, y in zip(left, right):
            ll += x * x
            rr += y * y
            lr += x * y
        if not math.isfinite(ll + rr):
            raise ValueError("Audio contains non-finite samples")
        self.peak = max(self.peak, max(left), -min(left), max(right), -min(right))
        self.left += sum(left)
        self.right += sum(right)
        self.ll += ll
        self.rr += rr
        self.lr += lr
        self.fast.add((ll + rr) / 2, len(left))
        self.slow.add((ll + rr) / 2, len(left))

    def metrics(self, frames):
        variance_l = self.ll - self.left ** 2 / frames
        variance_r = self.rr - self.right ** 2 / frames
        corr = None
        if variance_l > 0 and variance_r > 0:
            cov = self.lr - self.left * self.right / frames
            corr = max(-1.0, min(1.0, cov / math.sqrt(variance_l * variance_r)))
        power = (self.ll + self.rr) / (2 * frames)
        fast, slow = self.fast.value(), self.slow.value()
        return {
            "rms_dbfs": _power_db(power),
            "peak_dbfs": _power_db(self.peak ** 2),
            "crest_db": _power_db(self.peak ** 2 / power) if power else None,
            "correlation": corr,
            "mid_rms_dbfs": _power_db((self.ll + self.rr + 2 * self.lr) / (4 * frames)),
            "side_rms_dbfs": _power_db((self.ll + self.rr - 2 * self.lr) / (4 * frames)),
            "transient_to_sustain_db": _power_db(fast / slow) if slow else None,
        }


def _decompose(path, stem_dir):
    graph = [_INPUT + (",asplit=3[cross][mid_in][side_in]" if stem_dir else "[cross]")]
    graph.append("[cross]acrossover=split='120 500 4000':order=8th[sub_in][low_mid_in][mid_band_in][air_in]")
    graph.extend(("[sub_in]highpass=f=20[sub_edge]", "[air_in]lowpass=f=20000[air_edge]"))
    outputs = []
    labels = ("sub_edge", "low_mid_in", "mid_band_in", "air_edge")
    if stem_dir:
        for i, (label, key) in enumerate(zip(labels, _STEM_KEYS)):
            graph.append(f"[{label}]asplit=2[b{i}][{key}]")
        graph.extend(("[mid_in]pan=mono|c0=0.5*c0+0.5*c1[mid]", "[side_in]pan=mono|c0=0.5*c0-0.5*c1[side]"))
        outputs = [(key, stem_dir / f"{key}.wav") for key in _STEM_KEYS]
        labels = tuple(f"b{i}" for i in range(len(_BANDS)))
    graph.append(_merge(labels))
    stats = [_BandStats() for _ in _BANDS]
    stride = 2 * len(stats)
    frames = 0
    with _pcm(path, ";".join(graph), len(stats), outputs) as chunks:
        for chunk in chunks:
            frames += len(chunk) // stride
            for start in range(0, len(chunk), stride * _HOP):
                stop = min(len(chunk), start + stride * _HOP)
                for i, band in enumerate(stats):
                    band.add(chunk[start + 2 * i:stop:stride], chunk[start + 2 * i + 1:stop:stride])
    if not frames:
        raise ValueError("Audio does not contain any samples")
    return {"sample_rate": _RATE, "duration_seconds": frames / _RATE,
            "bands": {key: band.metrics(frames) for key, band in zip(_BANDS, stats)}, "stems": {}}


def decompose_audio(path, *, output_dir=None, write_stems=False):
    """Return band measurements and optional full-length 48 kHz float WAVs.

    The four stereo crossover bands cover 20–120, 120–500, 500–4000 and
    4000–20000 Hz, with overlapping filter slopes. The transient metric is
    the dB ratio of peak 10 ms to peak 150 ms mean-square envelopes (shorter
    windows use available audio). Undefined dB levels/ratios and correlation
    are None. Optional mono mid/side stems are (L+R)/2 and (L-R)/2 of the
    unfiltered input; the stereo mid-band stem is named mid_band.wav.
    Existing files are not overwritten. When output_dir is omitted and stems
    are requested, the caller owns the returned files and their temp folder.
    """
    if not write_stems:
        return _decompose(path, None)
    with tempfile.TemporaryDirectory(prefix="audio-decompose-") as scratch:
        stage = Path(scratch)
        result = _decompose(path, stage)
        root = Path(tempfile.mkdtemp(prefix="audio-stems-")) if output_dir is None else Path(output_dir).expanduser()
        root = root.resolve()
        created = []
        try:
            root.mkdir(parents=True, exist_ok=True)
            for key in _STEM_KEYS:
                dest = root / f"{key}.wav"
                with (stage / dest.name).open("rb") as source, dest.open("xb") as output:
                    created.append(dest)
                    shutil.copyfileobj(source, output)
                result["stems"][key] = str(dest)
        except BaseException:
            for dest in created:
                dest.unlink()
            if output_dir is None:
                root.rmdir()
            raise
        return result
