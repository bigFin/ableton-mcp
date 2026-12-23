"""Estimate masking between time-aligned audio stems using FFmpeg."""

import math
import subprocess
from io import BytesIO
from itertools import combinations, groupby, zip_longest
from pathlib import Path
from statistics import median

from .audio import BANDS, FIR_DELAY, RATE

_FRAME_SECONDS = 0.020
_FRAME_SAMPLES = round(RATE * _FRAME_SECONDS)
_BAND_NAMES = tuple(f"{low}-{high}" for low, high in BANDS)
_STREAMS = 1 + len(BANDS)  # Broadband, then the six bands
_DUCKING_FLOOR = 1e-12  # -120 dBFS
_CONFLICT_THRESHOLD = 20.0


def _filter_graph():
    inputs = "".join(f"[in{i}]" for i in range(len(BANDS)))
    # Fix the layout before splitting; otherwise amerge can negotiate mono
    # even for stereo input. aeval repeats the last channel for val(1) on
    # mono, preserving its level instead of applying a mono-to-stereo pan law.
    graph = [f"[0:a:0]aresample={RATE},aformat=channel_layouts=mono|stereo,"
             "aeval=exprs='val(0)|val(1)':channel_layout=stereo,"
             f"asplit={_STREAMS}[dry]{inputs}"]
    for i, (low, high) in enumerate(BANDS):
        # Compensate the FIR delay. The unfiltered branch also makes amerge
        # stop at the real end of the audio, before the flushed filter tail.
        graph.append(f"[in{i}]firequalizer=gain='if(gte(f,{low})*lt(f,{high}),0,-120)':"
                     f"delay={FIR_DELAY}:accuracy=2,atrim=start_sample={round(RATE * FIR_DELAY)}[band{i}]")
    bands = "".join(f"[band{i}]" for i in range(len(BANDS)))
    # All branches have the same channel layout, so amerge concatenates them
    # in input order. Average channel powers rather than summing waveforms:
    # stereo with opposite polarities should not be mistaken for silence.
    graph.append(f"[dry]{bands}amerge=inputs={_STREAMS},asetnsamples=n={_FRAME_SAMPLES}:p=0,"
                 "astats=metadata=1:reset=1:measure_perchannel=RMS_level:measure_overall=Number_of_samples,"
                 "ametadata=mode=print:file=-:direct=1,pan=mono|c0=c0[out]")
    return ";".join(graph)


def _decode(path):
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
               "-i", str(path), "-filter_complex_threads", "1", "-filter_complex", _filter_graph(),
               "-map", "[out]", "-c:a", "pcm_f32le", "-f", "null", "-"]
    try:
        data = subprocess.run(command, capture_output=True, check=True, timeout=120).stdout
    except FileNotFoundError as exc:
        raise RuntimeError("FFmpeg is required for masking analysis and was not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"FFmpeg timed out analyzing {path.name}") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"FFmpeg could not analyze {path.name}: {detail or exc.returncode}") from exc

    frames = []
    channels = []
    try:
        for line in BytesIO(data):
            key, _, value = line.partition(b"=")
            if key.endswith(b".RMS_level"):
                dbfs = float(value)
                if dbfs == -math.inf:
                    channels.append(0.0)
                elif math.isfinite(dbfs):
                    channels.append(10 ** (dbfs / 10))
                else:
                    raise ValueError("non-finite RMS")
            elif key == b"lavfi.astats.Overall.Number_of_samples":
                samples = int(float(value))
                width, remainder = divmod(len(channels), _STREAMS)
                if remainder or width != 2 or not 0 < samples <= _FRAME_SAMPLES:
                    raise ValueError("unexpected frame shape")
                powers = tuple(sum(channels[i:i + width]) / width for i in range(0, len(channels), width))
                frames.append((samples, powers))
                channels.clear()
        if channels or not frames:
            raise ValueError("missing or incomplete RMS frames")
    except (ValueError, OverflowError) as exc:
        raise RuntimeError(f"FFmpeg returned invalid audio analysis for {path.name}: {exc}") from exc
    return frames


def _dbfs(power):
    return round(10 * math.log10(power), 3) if power > 0 else None


def _stem_summary(path, label, frames):
    samples = sum(size for size, _ in frames)
    levels = [_dbfs(sum(size * powers[i] for size, powers in frames) / samples) for i in range(_STREAMS)]
    return {"label": label, "path": str(path), "rms_dbfs": levels[0],
            "bands_dbfs": dict(zip(_BAND_NAMES, levels[1:]))}


def _overlap(frames_a, frames_b):
    shared = [0.0] * len(BANDS)
    union = [0.0] * len(BANDS)
    for (size_a, a), (size_b, b) in zip_longest(frames_a, frames_b, fillvalue=(0, (0.0,) * _STREAMS)):
        common = min(size_a, size_b)
        for i, (pa, pb) in enumerate(zip(a[1:], b[1:])):
            union[i] += max(pa * size_a, pb * size_b)
            weaker = min(pa, pb)
            if not common or weaker <= 1e-8 or not a[0] or not b[0]:
                continue
            # Fade in between -80 and -55 dBFS. Also discount a band's
            # contribution if it is only a small part of either stem.
            audibility = min(1.0, (10 * math.log10(weaker) + 80) / 25)
            salience = min(1.0, pa / a[0], pb / b[0])
            shared[i] += common * audibility * math.sqrt(salience * pa * pb)
    return {band: round(100 * min(1.0, hit / total), 3) if total else 0.0
            for band, hit, total in zip(_BAND_NAMES, shared, union)}


def _ducking_depth(frames_a, frames_b, bpm):
    # Compare only full frames where both recordings exist. The end of a
    # shorter export should never be counted as a sidechain gain reduction.
    a, b = [], []
    for (size_a, pa), (size_b, pb) in zip(frames_a, frames_b):
        if size_a == size_b == _FRAME_SAMPLES:
            a.append(pa[0])
            b.append(pb[0])
    if len(a) < 3:
        return None
    threshold = max(10 ** (-55 / 10), max(a) * 10 ** (-12 / 10), median(a) * 10 ** (6 / 10))
    # A peak must stand out both from the baseline and as a short burst.
    # At fast tempos, limit the burst to half a beat rather than 160 ms.
    max_frames = 8
    if bpm is not None and bpm > 30 / (_FRAME_SECONDS * max_frames):
        max_frames = max(1, math.floor(30 / (_FRAME_SECONDS * bpm)))
    peak, rest = [], []
    for is_peak, run in groupby(zip(a, b), key=lambda frame: frame[0] >= threshold):
        levels = [power_b for _, power_b in run]
        if not is_peak:
            rest.extend(levels)
        elif len(levels) <= max_frames:
            peak.extend(levels)
    if not peak or len(rest) < 2 or len(peak) > 0.35 * (len(peak) + len(rest)):
        return None
    baseline = median(rest)
    if baseline <= _DUCKING_FLOOR:
        return None
    return round(10 * math.log10(baseline / max(_DUCKING_FLOOR, median(peak))), 3)


def _fix_hint(a, b, band, score, ducking):
    # Brief overlap can be worth addressing even when it doesn't rank as a
    # sustained conflict, especially when bass gets louder under the hits.
    if score >= 10 and band in _BAND_NAMES[:2] and ducking is not None and ducking < 2:
        return f"Sidechain {b} from {a}; try 2–4 dB of ducking on the hits."
    if score < _CONFLICT_THRESHOLD:
        return "No strong conflict detected; check in context before changing EQ."
    if band in _BAND_NAMES[:2]:
        return f"Choose which stem carries {band} Hz and try high-passing the other if it can spare the low end."
    if band == "120-350":
        return f"Try a 2–3 dB EQ cut in {band} Hz on whichever stem needs less body."
    return (f"Try a small EQ carve in {band} Hz on the less prominent stem, or separate the stems slightly "
            "in stereo and check the result in mono.")


def detect_masking(paths, *, labels=None, bpm=None):
    """Analyze 2–8 local stems aligned at their first sample, with no tempo warping.

    Return input-ordered ``stems`` and descending ``pairs`` with scores from
    0 to 100. Each pair reports its labels (``stem_a``, ``stem_b``), zero-based
    input indices, ``band_scores``, and ``overall_masking_score`` (the worst
    band, so one strong conflict isn't diluted by other bands). ``worst_band``
    is None when all scores are zero. ``top_conflicts`` is the first five
    pairs scoring at least 20. These scores are screening heuristics, not
    perceptual measurements or evidence that a sidechain compressor was used.

    ``ducking_depth_db`` compares B's median RMS during and outside A's short
    peaks (positive means quieter under A). It is None if A has no suitable
    peaks or B has no measurable non-peak baseline. BPM only bounds the peak
    duration; supplying it does not require exports to start on a beat.
    Silent RMS values are None so the result is JSON-safe.
    """
    if not isinstance(paths, list) or not 2 <= len(paths) <= 8:
        raise ValueError("paths must be a list of 2 to 8 audio files")
    if labels is not None and (not isinstance(labels, (list, tuple)) or len(labels) != len(paths)
                               or any(not isinstance(label, str) or not label.strip() for label in labels)):
        raise ValueError("labels must contain one non-empty string per path")
    if bpm is not None and (type(bpm) not in (int, float) or not 0 < bpm <= 60 * RATE / 4):
        raise ValueError("bpm must be positive and finite, with at least one sample per 16th note")
    sources = []
    for path in paths:
        try:
            source = Path(path).expanduser().absolute()
            if not source.is_file():
                raise ValueError
        except (TypeError, ValueError, OSError, RuntimeError) as exc:
            raise ValueError(f"Not an existing audio file: {path!r}") from exc
        sources.append(source)
    if labels is None:
        labels = [path.stem for path in sources]

    frames = [_decode(path) for path in sources]
    stems = [_stem_summary(path, label, env) for path, label, env in zip(sources, labels, frames)]
    pairs = []
    for i, j in combinations(range(len(stems)), 2):
        scores = _overlap(frames[i], frames[j])
        worst = max(scores, key=scores.get)
        score = scores[worst]
        worst = worst if score else None
        depth = _ducking_depth(frames[i], frames[j], bpm)
        pairs.append({"stem_a": labels[i], "stem_b": labels[j], "stem_a_index": i, "stem_b_index": j,
                      "band_scores": scores, "overall_masking_score": score,
                      "worst_band": worst, "worst_band_score": score,
                      "fix_hint": _fix_hint(labels[i], labels[j], worst, score, depth), "ducking_depth_db": depth})
    pairs.sort(key=lambda pair: pair["overall_masking_score"], reverse=True)
    conflicts = [pair for pair in pairs if pair["overall_masking_score"] >= _CONFLICT_THRESHOLD][:5]
    return {"stems": stems, "pairs": pairs, "top_conflicts": conflicts}
