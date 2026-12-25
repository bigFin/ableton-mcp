"""Pure-stdlib MIDI clip theory, harmony, rhythm, and dynamics analysis."""

import math
import re
from collections import Counter
from statistics import median

MIDI_ANALYSIS_MAX_NOTES = 8192
MIDI_ANALYSIS_ROLES = ("auto", "bass", "chords", "drums", "melody")
_BEAT_TOL = 0.08
_KICK_PITCHES = frozenset({35, 36})
_GM_DRUM_PITCHES = frozenset(range(35, 52))
_DRUM_SNARE_HAT_PITCHES = frozenset({37, 38, 39, 40, 42, 44, 46})
_DRUM_NAME = re.compile(r"\b(?:drums?|kicks?|kits?|perc(?:ussion)?|(?:hi[ -]?)?hats?|snares?|claps?|tops?|breaks?)\b", re.I)

_NOTE_TO_PC = {
    "c": 0, "b#": 0,
    "c#": 1, "db": 1,
    "d": 2,
    "d#": 3, "eb": 3,
    "e": 4, "fb": 4,
    "f": 5, "e#": 5,
    "f#": 6, "gb": 6,
    "g": 7,
    "g#": 8, "ab": 8,
    "a": 9,
    "a#": 10, "bb": 10,
    "b": 11, "cb": 11,
}
_PC_TO_NAME = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")

_SCALES = {
    "major": (0, 2, 4, 5, 7, 9, 11),
    "ionian": (0, 2, 4, 5, 7, 9, 11),
    "minor": (0, 2, 3, 5, 7, 8, 10),
    "natural_minor": (0, 2, 3, 5, 7, 8, 10),
    "aeolian": (0, 2, 3, 5, 7, 8, 10),
    "dorian": (0, 2, 3, 5, 7, 9, 10),
    "phrygian": (0, 1, 3, 5, 7, 8, 10),
    "lydian": (0, 2, 4, 6, 7, 9, 11),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10),
    "locrian": (0, 1, 3, 5, 6, 8, 10),
    "harmonic_minor": (0, 2, 3, 5, 7, 8, 11),
    "melodic_minor": (0, 2, 3, 5, 7, 9, 11),
    "minor_pentatonic": (0, 3, 5, 7, 10),
    "pentatonic_minor": (0, 3, 5, 7, 10),
    "major_pentatonic": (0, 2, 4, 7, 9),
    "pentatonic_major": (0, 2, 4, 7, 9),
    "blues": (0, 3, 5, 6, 7, 10),
    "minor_blues": (0, 3, 5, 6, 7, 10),
    "major_blues": (0, 2, 3, 4, 7, 9),
    "whole_tone": (0, 2, 4, 6, 8, 10),
    "diminished": (0, 2, 3, 5, 6, 8, 9, 11),
    "whole_half_diminished": (0, 2, 3, 5, 6, 8, 9, 11),
    "whole_half": (0, 2, 3, 5, 6, 8, 9, 11),
    "half_whole_diminished": (0, 1, 3, 4, 6, 7, 9, 10),
    "half_whole": (0, 1, 3, 4, 6, 7, 9, 10),
    "phrygian_dominant": (0, 1, 4, 5, 7, 8, 10),
    "spanish": (0, 1, 4, 5, 7, 8, 10),
    "hungarian_minor": (0, 2, 3, 6, 7, 8, 11),
    "chromatic": (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
}


def _finite_number(value, label, *, low=None, high=None, strictly_positive=False):
    if type(value) not in (int, float):
        raise ValueError(f"{label} must be a finite number")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    if strictly_positive and value <= 0:
        raise ValueError(f"{label} must be greater than zero")
    if low is not None and value < low:
        raise ValueError(f"{label} must be >= {low}")
    if high is not None and value > high:
        raise ValueError(f"{label} must be <= {high}")
    return value


def _nonneg_int(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _normalize_root(root):
    if not isinstance(root, str) or not root.strip():
        raise ValueError("root must be a note name such as 'C', 'D', 'F#', or 'Bb'")
    raw = root.strip()
    key = raw.casefold()
    if key not in _NOTE_TO_PC:
        raise ValueError(f"Unsupported scale root: {root!r}")
    canonical = raw[0].upper() + raw[1:].lower()
    return _NOTE_TO_PC[key], canonical


def _normalize_scale(scale):
    if not isinstance(scale, str) or not scale.strip():
        raise ValueError("scale must be a non-empty scale name such as 'minor' or 'major'")
    key = scale.strip().casefold().replace("-", "_").replace(" ", "_")
    while "__" in key:
        key = key.replace("__", "_")
    if key not in _SCALES:
        supported = ", ".join(sorted(_SCALES))
        raise ValueError(f"Unsupported scale {scale!r}; expected one of: {supported}")
    return key, _SCALES[key]


def _validate_notes(notes, origin=0.0):
    if not isinstance(notes, list):
        raise ValueError("notes must be a list of note objects")
    if len(notes) > MIDI_ANALYSIS_MAX_NOTES:
        raise ValueError(f"notes cannot exceed {MIDI_ANALYSIS_MAX_NOTES} entries")
    cleaned = []
    for index, item in enumerate(notes):
        if not isinstance(item, dict):
            raise ValueError(f"notes[{index}] must be an object")
        for required in ("pitch", "start_time", "duration"):
            if required not in item:
                raise ValueError(f"notes[{index}] is missing required field {required!r}")
        pitch = item["pitch"]
        if type(pitch) is not int or not 0 <= pitch <= 127:
            raise ValueError(f"notes[{index}].pitch must be an integer between 0 and 127")
        start_time = _finite_number(item["start_time"], f"notes[{index}].start_time") - origin
        duration = _finite_number(item["duration"], f"notes[{index}].duration", strictly_positive=True)
        if not math.isfinite(start_time + duration):
            raise ValueError(f"notes[{index}] must have a finite end time relative to the clip start")
        velocity_raw = item.get("velocity", 100)
        velocity = _finite_number(velocity_raw, f"notes[{index}].velocity", low=0, high=127)
        mute = item.get("mute", False)
        if type(mute) is not bool:
            raise ValueError(f"notes[{index}].mute must be a boolean")
        cleaned.append({
            "pitch": pitch,
            "start_time": start_time,
            "duration": duration,
            "velocity": velocity,
            "mute": mute,
        })
    return cleaned


def _is_dense_cluster(sorted_pitches):
    """Flag >=4-note stacks with tight semitone rubs, clusters, or altered/diminished tension."""
    if len(sorted_pitches) < 4:
        return False
    diffs = [b - a for a, b in zip(sorted_pitches, sorted_pitches[1:])]
    if any(d == 1 for d in diffs):
        return True
    if sorted_pitches[-1] - sorted_pitches[0] <= 6:
        return True
    if sum(1 for d in diffs if d <= 2) >= 2:
        return True
    for i, low in enumerate(sorted_pitches):
        for high in sorted_pitches[i + 1:]:
            if high - low == 13:
                return True
    pcs = sorted({p % 12 for p in sorted_pitches})
    tritone_pairs = 0
    pc_semitone = False
    for i, a in enumerate(pcs):
        for b in pcs[i + 1:]:
            interval = (b - a) % 12
            if interval == 6:
                tritone_pairs += 1
            elif interval in (1, 11):
                pc_semitone = True
    if tritone_pairs >= 2:
        return True
    if tritone_pairs >= 1 and pc_semitone:
        return True
    return False


def _sweep_polyphony_and_clusters(active_notes, *, detect_clusters):
    if not active_notes:
        return 0, []
    events = []
    for note in active_notes:
        start = round(note["start_time"], 6)
        end = round(note["start_time"] + note["duration"], 6)
        if end <= start:
            continue
        events.append((start, 1, note["pitch"]))
        events.append((end, -1, note["pitch"]))
    events.sort()

    sounding = Counter()
    poly = 0
    max_polyphony = 0
    dense_cluster_beats = []
    in_cluster = False
    i = 0
    total = len(events)
    while i < total:
        t = events[i][0]
        had_start = False
        while i < total and events[i][0] == t:
            _, change, pitch = events[i]
            poly += change
            if detect_clusters:
                sounding[pitch] += change
                if not sounding[pitch]:
                    del sounding[pitch]
            had_start |= change == 1
            i += 1
        next_t = events[i][0] if i < total else None
        if next_t is not None:
            if poly > max_polyphony:
                max_polyphony = poly
            if detect_clusters:
                is_cluster = _is_dense_cluster(sorted(sounding))
                if is_cluster and (not in_cluster or had_start):
                    beat_pos = round(t, 4)
                    if not dense_cluster_beats or dense_cluster_beats[-1] != beat_pos:
                        dense_cluster_beats.append(beat_pos)
                in_cluster = is_cluster
    return max_polyphony, dense_cluster_beats


def _infer_role(active_notes, max_polyphony, clip_name=None):
    if not active_notes:
        return "unknown"
    pitches = [n["pitch"] for n in active_notes]
    pitch_set = set(pitches)
    durations = [n["duration"] for n in active_notes]
    med_pitch = median(pitches)
    med_dur = median(durations)
    gm_ratio = sum(1 for p in pitches if p in _GM_DRUM_PITCHES) / len(pitches)
    has_kick = bool(pitch_set & _KICK_PITCHES)
    has_perc = bool(pitch_set & _DRUM_SNARE_HAT_PITCHES)
    if isinstance(clip_name, str) and _DRUM_NAME.search(clip_name.replace("_", " ")) and med_dur <= 0.75:
        return "drums"
    if gm_ratio >= 0.8 and med_dur <= 0.5 and has_kick and has_perc:
        return "drums"
    if med_pitch <= 50 and max_polyphony <= 2:
        return "bass"
    if max_polyphony >= 3:
        return "chords"
    return "melody"


def _occupied_ratio(active_notes, length_beats):
    intervals = []
    for note in active_notes:
        start = max(0.0, note["start_time"])
        end = min(length_beats, note["start_time"] + note["duration"])
        if end > start:
            intervals.append((start, end))
    if not intervals:
        return 0.0, 1.0
    intervals.sort()
    occupied = 0.0
    cur_start, cur_end = intervals[0]
    for start, end in intervals[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            occupied += cur_end - cur_start
            cur_start, cur_end = start, end
    occupied += cur_end - cur_start
    occ_ratio = round(min(1.0, max(0.0, occupied / length_beats)), 4)
    rest_ratio = round(max(0.0, 1.0 - occ_ratio), 4)
    return occ_ratio, rest_ratio


def _repetitive_offbeat_run(active_notes, length_beats):
    total_beats = max(1, math.ceil(length_beats - 1e-6))
    onbeat_beats = set()
    offbeat_beats = set()
    for note in active_notes:
        t = note["start_time"]
        if t < -_BEAT_TOL or t >= length_beats + _BEAT_TOL:
            continue
        nearest = round(t)
        if abs(t - nearest) <= _BEAT_TOL and 0 <= nearest < total_beats:
            onbeat_beats.add(nearest)
        beat = math.floor(t)
        frac = t - beat
        if 0 <= beat < total_beats and 0.40 <= frac <= 0.62:
            offbeat_beats.add(beat)
    best = 0
    run = 0
    previous = -2
    for beat in sorted(offbeat_beats - onbeat_beats):
        run = run + 1 if beat == previous + 1 else 1
        best = max(best, run)
        previous = beat
    return best


def _kick_pocket(active_notes, beats_per_bar):
    onbeat_kicks = 0
    offbeat_kicks = 0
    bars_with_downbeat = set()
    offbeat_kick_bars = []
    for note in active_notes:
        if note["pitch"] not in _KICK_PITCHES:
            continue
        t = note["start_time"]
        bar = max(0, math.floor((t + _BEAT_TOL) / beats_per_bar))
        bar_time = t - bar * beats_per_bar
        frac = bar_time % 1.0
        is_onbeat = min(frac, 1.0 - frac) <= _BEAT_TOL
        if abs(bar_time) <= _BEAT_TOL:
            bars_with_downbeat.add(bar)
        if is_onbeat:
            onbeat_kicks += 1
        else:
            offbeat_kicks += 1
            offbeat_kick_bars.append(bar)
    unanchored = sum(1 for bar in offbeat_kick_bars if bar not in bars_with_downbeat)
    return onbeat_kicks, offbeat_kicks, unanchored


def analyze_midi_clip(
    *,
    track_index=None,
    clip_index=None,
    arrangement=False,
    set_generation=None,
    notes=None,
    length_beats=None,
    root=None,
    scale=None,
    role="auto",
    read_clip_fn=None,
    read_set_fn=None,
):
    """Audit a live or inline MIDI clip for theory, tension, bass motion, pocket, and dynamics."""
    if role not in MIDI_ANALYSIS_ROLES:
        raise ValueError(f"role must be one of: {', '.join(MIDI_ANALYSIS_ROLES)}")
    if type(arrangement) is not bool:
        raise ValueError("arrangement must be a boolean")
    if set_generation is not None and (not isinstance(set_generation, str) or not set_generation):
        raise ValueError("set_generation must be a non-empty string")

    has_live = track_index is not None or clip_index is not None or arrangement or set_generation is not None
    has_inline = notes is not None or length_beats is not None
    if has_live and has_inline:
        raise ValueError("Cannot mix live clip parameters (track_index/clip_index/arrangement/set_generation) with inline notes/length_beats")
    if not has_live and not has_inline:
        raise ValueError("Provide either (track_index, clip_index) for a live clip or (notes, length_beats) for offline analysis")

    if (root is None) != (scale is None):
        raise ValueError("Provide both root and scale together")
    root_pc = None
    root_label = None
    scale_label = None
    scale_intervals = None
    if root is not None:
        root_pc, root_label = _normalize_root(root)
        scale_label, scale_intervals = _normalize_scale(scale)

    clip_name = None
    beats_per_bar = 4.0
    source_meta = {}
    if has_live:
        if track_index is None or clip_index is None:
            raise ValueError("Both track_index and clip_index are required for live clip analysis")
        t_idx = _nonneg_int(track_index, "track_index")
        c_idx = _nonneg_int(clip_index, "clip_index")
        if read_clip_fn is None:
            raise RuntimeError("Live bridge reader is not configured")
        clip_params = {"track_index": t_idx, "clip_index": c_idx, "arrangement": arrangement, "include_notes": True}
        if set_generation is not None:
            clip_params["set_generation"] = set_generation
        clip = read_clip_fn(**clip_params)
        if not clip.get("is_midi_clip"):
            raise ValueError("Target clip is not a MIDI clip")
        clip_length = _finite_number(clip.get("length"), "clip.length", strictly_positive=True)
        origin_field = "loop_start" if clip.get("looping") else "start_marker"
        origin_value = clip.get(origin_field)
        origin = _finite_number(origin_value, f"clip.{origin_field}") if origin_value is not None else 0.0
        parsed_notes = _validate_notes(clip.get("notes"), origin)
        clip_name = clip.get("name")
        sig_num = clip.get("signature_numerator")
        sig_den = clip.get("signature_denominator")
        if type(sig_num) is int and sig_num > 0 and type(sig_den) is int and sig_den > 0:
            beats_per_bar = sig_num * (4.0 / sig_den)
        source_meta = {
            "source": "live",
            "track_index": t_idx,
            "clip_index": c_idx,
            "arrangement": arrangement,
            "clip_name": clip_name,
        }
        if root is None and read_set_fn is not None:
            try:
                guard = {"set_generation": set_generation} if set_generation is not None else {}
                song = read_set_fn(**guard)
            except (OSError, RuntimeError):
                song = None
            if isinstance(song, dict) and song.get("scale_mode"):
                song_root = song.get("root_note")
                song_scale = song.get("scale_name")
                if type(song_root) is int and 0 <= song_root <= 11 and isinstance(song_scale, str):
                    try:
                        scale_label, scale_intervals = _normalize_scale(song_scale)
                        root_pc = song_root
                        root_label = _PC_TO_NAME[song_root]
                    except ValueError:
                        pass
    else:
        if notes is None or length_beats is None:
            raise ValueError("Both notes and length_beats are required for inline analysis")
        clip_length = _finite_number(length_beats, "length_beats", strictly_positive=True)
        parsed_notes = _validate_notes(notes)
        source_meta = {"source": "inline"}

    active_notes = [n for n in parsed_notes if not n["mute"]]
    note_count = len(parsed_notes)
    active_note_count = len(active_notes)
    muted_note_count = note_count - active_note_count

    if active_notes:
        pitches = [n["pitch"] for n in active_notes]
        min_midi = min(pitches)
        max_midi = max(pitches)
        pitch_range = {
            "min_midi": min_midi,
            "max_midi": max_midi,
            "span_semitones": max_midi - min_midi,
            "unique_pitches": len(set(pitches)),
        }
    else:
        pitch_range = {
            "min_midi": None,
            "max_midi": None,
            "span_semitones": None,
            "unique_pitches": 0,
        }

    max_polyphony, dense_cluster_beats = _sweep_polyphony_and_clusters(
        active_notes, detect_clusters=(role != "drums")
    )
    resolved_role = _infer_role(active_notes, max_polyphony, clip_name=clip_name) if role == "auto" else role
    if resolved_role == "drums":
        dense_cluster_beats = []

    # Scale & harmony
    in_scale_ratio = None
    out_of_scale_notes = []
    if scale_intervals is not None and root_pc is not None and resolved_role != "drums" and active_notes:
        allowed_pcs = {(root_pc + interval) % 12 for interval in scale_intervals}
        for note in active_notes:
            if note["pitch"] % 12 not in allowed_pcs:
                out_of_scale_notes.append({"pitch": note["pitch"], "time": round(note["start_time"], 4)})
        out_of_scale_notes.sort(key=lambda item: (item["time"], item["pitch"]))
        in_scale_ratio = round((active_note_count - len(out_of_scale_notes)) / active_note_count, 4)

    # Rhythm & negative space
    occupied_beat_ratio, rest_ratio = _occupied_ratio(active_notes, clip_length)
    if active_notes:
        onbeat_count = 0
        for note in active_notes:
            frac = note["start_time"] % 1.0
            if min(frac, 1.0 - frac) <= _BEAT_TOL:
                onbeat_count += 1
        onbeat_ratio = round(onbeat_count / active_note_count, 4)
        offbeat_ratio = round(max(0.0, 1.0 - onbeat_ratio), 4)
    else:
        onbeat_ratio = 0.0
        offbeat_ratio = 0.0

    repetitive_offbeat_run = _repetitive_offbeat_run(active_notes, clip_length)
    onbeat_kicks = 0
    offbeat_kick_count = 0
    unanchored_offbeat_kicks = 0
    if resolved_role == "drums":
        onbeat_kicks, offbeat_kick_count, unanchored_offbeat_kicks = _kick_pocket(active_notes, beats_per_bar)

    # Bass motion
    if resolved_role == "bass":
        bass_unique_pitch_classes = len({n["pitch"] % 12 for n in active_notes})
        is_multi_bar = clip_length > beats_per_bar + 1e-6
        monotonous_bass = bool(is_multi_bar and active_note_count >= 2 and bass_unique_pitch_classes == 1)
    else:
        bass_unique_pitch_classes = None
        monotonous_bass = False

    # Velocity dynamics
    if active_notes:
        velocities = [n["velocity"] for n in active_notes]
        vel_min = round(min(velocities), 3)
        vel_max = round(max(velocities), 3)
        mean_vel = sum(velocities) / len(velocities)
        vel_std = round(math.sqrt(sum((v - mean_vel) ** 2 for v in velocities) / len(velocities)), 3)
    else:
        vel_min = None
        vel_max = None
        vel_std = None

    # Concise plain-English warnings
    warnings = []
    if active_note_count == 0:
        warnings.append("Clip contains no active (unmuted) notes.")
    if out_of_scale_notes:
        warnings.append(
            f"{len(out_of_scale_notes)} of {active_note_count} active notes fall outside "
            f"{root_label} {scale_label} (in-scale ratio {in_scale_ratio:.0%})."
        )
    if dense_cluster_beats:
        preview = ", ".join(f"{b:g}" for b in dense_cluster_beats[:6])
        if len(dense_cluster_beats) > 6:
            preview += ", ..."
        warnings.append(
            f"Dense or altered >=4-note chord cluster detected at {len(dense_cluster_beats)} "
            f"beat position(s): {preview}."
        )
    if repetitive_offbeat_run >= 8:
        warnings.append(
            f"Repetitive offbeat pattern runs for {repetitive_offbeat_run} consecutive beats; "
            "vary the rhythm or add rests."
        )
    if resolved_role == "drums":
        if unanchored_offbeat_kicks > 0:
            warnings.append(
                f"{offbeat_kick_count} offbeat kick(s) detected ({unanchored_offbeat_kicks} without "
                "a bar downbeat anchor); check low-end pocket stability."
            )
        elif offbeat_kick_count >= 2 and offbeat_kick_count > onbeat_kicks:
            warnings.append(
                f"{offbeat_kick_count} offbeat kicks outnumber {onbeat_kicks} on-beat kicks; "
                "check low-end pocket stability."
            )
    if monotonous_bass:
        warnings.append(
            f"Monotonous bassline: only 1 pitch class used across {clip_length:g} beats; "
            "add root-fifth or passing-tone movement."
        )
    if active_note_count >= 4 and vel_std == 0.0:
        warnings.append(
            f"Flat velocity across all {active_note_count} active notes (velocity {vel_min:g}, std 0); "
            "add dynamic variation to avoid a robotic feel."
        )
    distinct_onsets = len({round(n["start_time"], 3) for n in active_notes})
    if (resolved_role != "drums" and active_note_count >= 4 and distinct_onsets >= 4
            and clip_length >= beats_per_bar and rest_ratio < 0.05):
        warnings.append(
            f"Crowded phrasing with minimal negative space (rest ratio {rest_ratio:.0%}); "
            "shorten notes or leave rests so the groove can breathe."
        )

    scale_clause = (
        f", {in_scale_ratio:.0%} in {root_label} {scale_label}"
        if in_scale_ratio is not None else ""
    )
    if not warnings:
        summary = (
            f"Clean {resolved_role} clip ({active_note_count} active notes over {clip_length:g} beats"
            f"{scale_clause}, rest ratio {rest_ratio:.0%}, max polyphony {max_polyphony}, "
            f"velocity std {vel_std}); no musical warnings."
        )
    else:
        summary = (
            f"{resolved_role.capitalize()} clip ({active_note_count} active notes over {clip_length:g} beats"
            f"{scale_clause}, rest ratio {rest_ratio:.0%}, max polyphony {max_polyphony}) "
            f"flagged {len(warnings)} warning(s): {'; '.join(warnings)}"
        )

    return {
        **source_meta,
        "length_beats": round(clip_length, 4),
        "role": resolved_role,
        "role_requested": role,
        "root": root_label,
        "scale": scale_label,
        "note_count": note_count,
        "active_note_count": active_note_count,
        "muted_note_count": muted_note_count,
        "pitch_range": pitch_range,
        "in_scale_ratio": in_scale_ratio,
        "out_of_scale_notes": out_of_scale_notes,
        "max_polyphony": max_polyphony,
        "dense_cluster_beats": dense_cluster_beats,
        "occupied_beat_ratio": occupied_beat_ratio,
        "rest_ratio": rest_ratio,
        "onbeat_ratio": onbeat_ratio,
        "offbeat_ratio": offbeat_ratio,
        "repetitive_offbeat_run": repetitive_offbeat_run,
        "offbeat_kick_count": offbeat_kick_count,
        "bass_unique_pitch_classes": bass_unique_pitch_classes,
        "monotonous_bass": monotonous_bass,
        "velocity_min": vel_min,
        "velocity_max": vel_max,
        "velocity_std": vel_std,
        "warnings": warnings,
        "summary": summary,
    }
