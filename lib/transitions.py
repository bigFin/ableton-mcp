"""Build transition payloads for the Ableton MCP bridge without contacting Live."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any

from remote_script.Ableton_MCP.operations import ENVELOPE_STEP_LIMIT, Operations

MIDI_NOTE_LIMIT = 8192  # Maximum size of an edit_notes payload.
SUPPORTED_CURVES = ("linear", "ease", "exp_in", "exp_out")


def _finite_number(value: Any, label: str, *, lo=None, hi=None, strictly_positive=False) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{label} must be a finite number")
    try:
        value = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    if strictly_positive and value <= 0:
        raise ValueError(f"{label} must be greater than zero")
    if lo is not None and value < lo:
        raise ValueError(f"{label} must be >= {lo}")
    if hi is not None and value > hi:
        raise ValueError(f"{label} must be <= {hi}")
    return value


def _strict_int(value: Any, label: str, *, lo: int, hi: int) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer")
    if value < lo:
        raise ValueError(f"{label} must be >= {lo}")
    if value > hi:
        raise ValueError(f"{label} must be <= {hi}")
    return value


def _window(start, end, start_label, end_label):
    start = _finite_number(start, start_label)
    end = _finite_number(end, end_label)
    if end <= start or not math.isfinite(end - start):
        raise ValueError(f"{end_label} must be greater than {start_label} with a finite span")
    return start, end


def _ease(x: float) -> float:
    return 0.5 - 0.5 * math.cos(math.pi * x)


def _exp_in(x: float) -> float:
    return math.expm1(3 * x) / math.expm1(3)


def _interpolate(start: float, end: float, progress: float) -> float:
    if progress == 0:
        return start
    if progress == 1:
        return end
    # Weight opposing signs separately so a finite pair can have an infinite difference.
    if start < 0 < end or end < 0 < start:
        return (1 - progress) * start + progress * end
    value = start + progress * (end - start)
    return min(max(start, end), max(min(start, end), value))


def _envelope_steps(start: float, end: float, values: Sequence[float]) -> list[dict[str, float]]:
    span = end - start
    count = len(values)
    steps = []
    time = start
    for i, value in enumerate(values, 1):
        next_time = end if i == count else start + span * (i / count)
        duration = next_time - time
        if duration <= 0 or not math.isfinite(time + duration) or time + duration <= time:
            raise ValueError("Envelope steps must have positive, finite durations")
        steps.append({"time": time, "duration": duration, "value": value})
        time = next_time
    return steps


def build_envelope_ramp(
    start_time: float,
    end_time: float,
    start_value: float,
    end_value: float,
    steps: int = 24,
    curve: str = "ease",
) -> list[dict[str, float]]:
    """Build explicit ``edit_envelopes(steps=...)`` steps in clip-local time.

    The first step starts at start_time; the last holds end_value up to end_time.
    Values use the selected parameter's raw units. No endpoint step is added after end_time.
    """
    start, end = _window(start_time, end_time, "start_time", "end_time")
    v0 = _finite_number(start_value, "start_value")
    v1 = _finite_number(end_value, "end_value")
    count = _strict_int(steps, "steps", lo=2, hi=ENVELOPE_STEP_LIMIT)
    if curve not in SUPPORTED_CURVES:
        raise ValueError(f"curve must be one of {', '.join(SUPPORTED_CURVES)}")

    values = [v0]
    for i in range(1, count - 1):
        u = i / (count - 1)
        if curve == "ease":
            u = _ease(u)
        elif curve == "exp_in":
            u = _exp_in(u)
        elif curve == "exp_out":
            u = 1 - _exp_in(1 - u)
        values.append(_interpolate(v0, v1, u))
    values.append(v1)
    return _envelope_steps(start, end, values)


def apply_pre_drop_void(
    notes: Sequence[dict[str, Any]],
    void_start_beat: float,
    void_end_beat: float,
    keep_pitches: Iterable[int] | None = None,
) -> list[dict[str, Any]]:
    """Silence a half-open beat range without mutating notes or retriggering tails.

    Use a full clip note list, or include sustained notes that start before the void
    when reading a region. Output retains note fields but drops read-only note IDs.
    For a full clip, write back with edit_notes in replace_all mode, not append mode.
    """
    if not isinstance(notes, Sequence) or isinstance(notes, (str, bytes, bytearray)):
        raise ValueError("notes must be a sequence of MIDI note dicts")
    v0, v1 = _window(void_start_beat, void_end_beat, "void_start_beat", "void_end_beat")
    if keep_pitches is None:
        preserved = set()
    elif isinstance(keep_pitches, (str, bytes, bytearray, dict)) or not isinstance(keep_pitches, Iterable):
        raise ValueError("keep_pitches must be an iterable of MIDI pitch integers or None")
    else:
        preserved = {_strict_int(p, "keep_pitches pitch", lo=0, hi=127) for p in keep_pitches}

    output = []
    for raw_note in notes:
        if not isinstance(raw_note, dict):
            raise ValueError("Each note must be a dict")
        note = raw_note.copy()
        note.pop("note_id", None)
        try:
            pitch, start, duration, *_ = Operations.note_values(note)
        except OverflowError as exc:
            raise ValueError("Note fields must be finite numbers") from exc
        if pitch not in preserved and start < v1 and start + duration > v0:
            if start >= v0:
                continue
            trimmed = v0 - start
            if start + trimmed > v0:
                trimmed = math.nextafter(trimmed, 0)
            if start + trimmed <= start:
                continue
            note["duration"] = trimmed
        if len(output) == MIDI_NOTE_LIMIT:
            raise ValueError(f"Pre-drop void output exceeds maximum of {MIDI_NOTE_LIMIT} MIDI notes")
        output.append(note)
    return output


def build_reverb_throw_steps(
    throw_start: float,
    throw_end: float,
    base_wet: float = 0.25,
    peak_wet: float = 0.68,
    steps: int = 16,
) -> list[dict[str, float]]:
    """Swell a 0–1 wet or send parameter, peaking in the step at or before the midpoint."""
    start, end = _window(throw_start, throw_end, "throw_start", "throw_end")
    base = _finite_number(base_wet, "base_wet", lo=0.0, hi=1.0)
    peak = _finite_number(peak_wet, "peak_wet", lo=0.0, hi=1.0)
    if peak < base:
        raise ValueError("peak_wet must be greater than or equal to base_wet")
    count = _strict_int(steps, "steps", lo=3, hi=ENVELOPE_STEP_LIMIT)

    middle = count // 2
    tail = count - 1 - middle
    values = [base]
    values.extend(_interpolate(base, peak, _ease(i / middle)) for i in range(1, middle))
    values.append(peak)
    values.extend(_interpolate(peak, base, _ease(i / tail)) for i in range(1, tail))
    values.append(base)
    return _envelope_steps(start, end, values)


def _roll_subdivisions(start: float, end: float) -> list[float]:
    if start == end:
        return [start]
    # Use roughly one stage per halving, with geometric spacing for other ratios.
    log_start = math.log2(start)
    octaves = log_start - math.log2(end)
    changes = max(1, round(octaves))
    return [start, *(2 ** (log_start - octaves * i / changes) for i in range(1, changes)), end]


def build_snare_roll(
    start_beat: float,
    end_beat: float,
    pitch: int = 39,
    start_subdivision: float = 0.5,
    end_subdivision: float = 0.25,
    vel_start: float = 80,
    vel_end: float = 124,
) -> list[dict[str, int | float]]:
    """Build clip-local MIDI hits that get denser and louder before end_beat.

    Each stage uses one beat spacing. Changes happen on the first hit at or after
    the stage boundary, so off-grid boundaries do not introduce a shortened gap.
    A window with only one hit uses vel_start.
    """
    start, end = _window(start_beat, end_beat, "start_beat", "end_beat")
    midi_pitch = _strict_int(pitch, "pitch", lo=0, hi=127)
    sub_start = _finite_number(start_subdivision, "start_subdivision", strictly_positive=True)
    sub_end = _finite_number(end_subdivision, "end_subdivision", strictly_positive=True)
    if sub_end > sub_start:
        raise ValueError("end_subdivision must be <= start_subdivision for an accelerating roll")
    v0 = _finite_number(vel_start, "vel_start", lo=1.0, hi=127.0)
    v1 = _finite_number(vel_end, "vel_end", lo=1.0, hi=127.0)
    if v1 < v0:
        raise ValueError("vel_end must be >= vel_start")

    subdivisions = _roll_subdivisions(sub_start, sub_end)
    notes: list[dict[str, int | float]] = []
    span = end - start
    onset = anchor = start
    stage = index = 0
    while onset < end:
        if len(notes) == MIDI_NOTE_LIMIT:
            raise ValueError(f"Snare roll exceeds maximum of {MIDI_NOTE_LIMIT} MIDI notes")
        next_stage = min(len(subdivisions) - 1, int((onset - start) / span * len(subdivisions)))
        if next_stage != stage:
            stage, anchor, index = next_stage, onset, 0
        index += 1
        # Evaluate each stage from its origin rather than accumulating beat drift.
        boundary = min(end, anchor + index * subdivisions[stage])
        # Decimal beat grids can land one float below the endpoint (e.g. 3 * 0.3).
        # Don't emit a sliver of a hit there, but keep grids that really are that fine.
        if math.nextafter(boundary, math.inf) == end and end - boundary < (boundary - onset) / 2:
            boundary = end
        slot = boundary - onset
        if slot <= 0:
            raise ValueError("Subdivision is too small for finite beat progression")
        duration = slot / 2
        if onset + duration <= onset:
            duration = slot
        notes.append({"pitch": midi_pitch, "start_time": onset, "duration": duration})
        onset = boundary

    onset_span = notes[-1]["start_time"] - start
    for note in notes:
        progress = ((note["start_time"] - start) / onset_span) ** 1.2 if onset_span else 0.0
        note["velocity"] = round(_interpolate(v0, v1, progress))
    return notes
