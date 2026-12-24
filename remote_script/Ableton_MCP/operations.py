"""Main-thread Live 12.4 LOM operations. Indices are zero-based."""

import importlib
import math
import re
import sys
from contextlib import contextmanager
from time import monotonic
from uuid import uuid4

from .wire import UnknownMethod

OPERATIONS = (
    "read_set", "read_track", "read_clip", "read_device", "edit_notes", "edit_envelopes",
    "edit_device", "delete_device", "edit_mixer", "playback", "library_search", "load_preset", "telemetry", "ping",
    "edit_scene", "build_scene", "edit_clip", "arrange_clip", "arrange_scene", "read_arrangement", "clear_arrangement",
    "cue_points",
    "edit_song", "create_track", "rename_track", "read_meters",
    "find_tracks", "track_chain_summary", "snapshot_mixer", "color_scenes",
    "refresh_control_surfaces",
)
BROWSER_SCOPES = (
    "user_library", "packs", "sounds", "drums", "instruments", "audio_effects", "midi_effects", "plugins",
)
NOTE_FIELDS = ("pitch", "start_time", "duration", "velocity", "mute", "probability",
               "velocity_deviation", "release_velocity")
ENVELOPE_STEP_LIMIT = 1024
ENVELOPE_RAMP_FIELDS = {"start_time", "end_time", "start_value", "end_value"}
KEY_PARAMETER = re.compile(
    r"\b(?:gain|bass mono|bass freq|width|freq(?:uency)?|resonance|dry wet|threshold|ratio|mix|output|"
    r"decay|feedback|amount|drive|bits|downsample)\b"
)


def integer(value, label, lo=0, hi=None):
    if type(value) is not int or value < lo or (hi is not None and value > hi):
        raise ValueError(f"Invalid {label}: expected integer >= {lo}" + (f" and <= {hi}" if hi is not None else ""))
    return value


def number(value, label, lo=None, hi=None):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or (lo is not None and value < lo) or (hi is not None and value > hi)):
        raise ValueError(f"Invalid {label}: expected finite number in [{lo}, {hi}]")
    return float(value)


def boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label} must be a boolean")
    return value


def text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a nonempty string")
    return value


def positive(value, label):
    value = number(value, label, 0)
    if value == 0:
        raise ValueError(f"{label} must be greater than zero")
    return value


CLIP_SETTINGS = {"looping": boolean, "loop_start": number, "loop_end": number,
                 "start_marker": number, "end_marker": number, "color_index": integer}
SONG_SETTINGS = {"tempo": lambda v, k: number(v, k, 20, 999),
                 "root_note": lambda v, k: integer(v, k, 0, 11), "scale_name": text, "scale_mode": boolean,
                 "loop_start": lambda v, k: number(v, k, 0), "loop_length": positive, "loop": boolean,
                 "current_song_time": lambda v, k: number(v, k, 0), "metronome": boolean,
                 "back_to_arranger": lambda v, k: 1 if boolean(v, k) else 0}
TRANSPORT_FIELDS = ("is_playing", "current_song_time", "loop", "loop_start", "loop_length")


def validated_settings(options, validators):
    unknown = options.keys() - validators.keys()
    if unknown:
        raise ValueError(f"Unsupported settings: {', '.join(sorted(unknown))}")
    return {key: validate(options[key], key) for key, validate in validators.items() if key in options}


def array(value, label, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"{label} must be an array of at most {limit} items")
    return value


def extend_envelope_ramp(values, ramp, param):
    if (not isinstance(ramp, dict) or not ENVELOPE_RAMP_FIELDS <= ramp.keys()
            or ramp.keys() - ENVELOPE_RAMP_FIELDS - {"curve", "step_beats"}):
        raise ValueError("Each ramp needs start_time, end_time, start_value and end_value")
    start, end, start_value, end_value = (number(ramp[k], k) for k in
                                          ("start_time", "end_time", "start_value", "end_value"))
    span = end - start
    if span <= 0 or not math.isfinite(span):
        raise ValueError("Ramp end_time must be after start_time with a finite duration")
    step = positive(ramp.get("step_beats", 0.0625), "step_beats")
    curve = ramp.get("curve", "linear")
    if curve not in ("linear", "ease"):
        raise ValueError("Ramp curve must be linear or ease")

    # Sample the curve on the requested beat grid, then hold the exact end value
    # for one step. Clip a partial interval so the endpoint starts at end_time.
    t = start
    for i in range(1, ENVELOPE_STEP_LIMIT - len(values) + 1):
        if t == end:
            next_t, value = end + step, end_value
        else:
            next_t = min(end, start + i * step)
            u = (t - start) / span
            if curve == "ease":
                u = 0.5 - 0.5 * math.cos(math.pi * u)
            value = (1 - u) * start_value + u * end_value
        duration = next_t - t
        if duration <= 0 or not math.isfinite(duration) or not math.isfinite(t + duration):
            raise ValueError("Ramp step_beats must produce positive, finite envelope steps")
        values.append((t, duration, min(param.max, max(param.min, value))))
        if t == end:
            return
        t = next_t
    raise ValueError(f"Expanded envelope must contain at most {ENVELOPE_STEP_LIMIT} steps")


def indexed(items, index, label):
    return items[integer(index, label, 0, len(items) - 1)]


def fields(obj, *names):
    return {name: getattr(obj, name) for name in names}


def value_string(param, value):
    formatter = getattr(param, "str_for_value", None)
    return str(formatter(value) if formatter is not None else value)


def edit_value(parameter, value):
    if not parameter.is_enabled:
        raise ValueError(f"Parameter {parameter.name!r} is disabled")
    return number(value, parameter.name, parameter.min, parameter.max)


DISPLAY_NUMBER = re.compile(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?|[+-]?inf)\s*(khz|hz|db|ms|s|%)?",
                            re.IGNORECASE)


def display_number(value, name):
    match = DISPLAY_NUMBER.fullmatch(value.strip().replace("−", "-").replace("∞", "inf"))
    if not match:
        raise ValueError(f"{name!r}: expected a number with optional Hz, kHz, dB, ms, s, or %; got {value!r}")
    magnitude, unit = float(match[1]), (match[2] or "").lower()
    if unit == "khz":
        magnitude, unit = magnitude * 1000, "hz"
    elif unit == "s":
        magnitude, unit = magnitude * 1000, "ms"
    return magnitude, unit


def display_edit_value(param, value):
    if not param.is_enabled:
        raise ValueError(f"Parameter {param.name!r} is disabled")
    label = text(value, "display_value").strip()
    if not label:
        raise ValueError("display_value must not be blank")
    try:
        items = tuple(param.value_items or ())
    except (AttributeError, RuntimeError):  # Live does not expose value_items for every parameter.
        items = ()
    lo, hi = param.min, param.max
    if param.is_quantized or items:
        steps = range(math.ceil(lo), math.floor(hi) + 1)
        matches = [step for step, item in zip(steps, items) if item.strip().casefold() == label.casefold()]
        if not matches:
            if len(steps) > 4096:
                raise ValueError(f"{param.name!r} has too many steps to match by label; use raw value")
            matches = [step for step in steps if param.str_for_value(step).strip().casefold() == label.casefold()]
        if len(matches) != 1:
            raise ValueError(f"{param.name!r}: no unique quantized label matching {label!r}")
        return edit_value(param, matches[0])

    target, target_unit = display_number(label, param.name)
    if not math.isfinite(target):
        raise ValueError("display_value must be finite")

    def sample(raw):
        shown, unit = display_number(param.str_for_value(raw), param.name)
        if target_unit and unit != target_unit:
            raise ValueError(f"{param.name!r}: display unit mismatch ({target_unit!r} vs {unit or 'unitless'!r})")
        return shown, unit

    probes = [lo] + [lo + (hi - lo) * i / 8 for i in range(1, 8)] + [hi]
    samples = [sample(raw) for raw in probes]
    unit = samples[0][1]
    if any(u != unit for _, u in samples):
        raise ValueError(f"{param.name!r}: display unit changes across its range; use raw value")
    direction = 1 if samples[-1][0] > samples[0][0] else -1
    shown = [output * direction for output, _ in samples]
    if shown[0] == shown[-1] or any(a > b for a, b in zip(shown, shown[1:])):
        raise ValueError(f"{param.name!r}: display values are not monotonic; use raw value")
    target *= direction
    if not shown[0] <= target <= shown[-1]:
        raise ValueError(f"{param.name!r}: display_value {label!r} is out of range")
    if target in shown:
        return edit_value(param, probes[shown.index(target)])
    i = next(i for i in range(1, len(shown)) if shown[i] > target)
    lo, hi, low, high = probes[i - 1], probes[i], shown[i - 1], shown[i]
    for _ in range(18):
        mid = (lo + hi) / 2
        value_at_mid, mid_unit = sample(mid)
        if mid_unit != unit:
            raise ValueError(f"{param.name!r}: display unit changes across its range; use raw value")
        value_at_mid *= direction
        if not low <= value_at_mid <= high:
            raise ValueError(f"{param.name!r}: display values are not monotonic; use raw value")
        if value_at_mid == target:
            return edit_value(param, mid)
        if value_at_mid < target:
            lo, low = mid, value_at_mid
        else:
            hi, high = mid, value_at_mid
    return edit_value(param, lo if target - low <= high - target else hi)


def check_editable(track):
    if track.is_frozen:
        raise ValueError(f"Track {track.name!r} is frozen")


class Operations:
    def __init__(self, live, get_song):
        self.live = live
        self.get_song = get_song
        self.song = None
        self.generation = None
        self._undo_song = None
        self._mixer_snapshots = {}
        self.app = live.Application.get_application()
        self.live_version = ".".join(str(getattr(self.app, f"get_{part}_version")())
                                     for part in ("major", "minor", "bugfix"))
        self.probe = {"python_version": sys.version}
        for name in ("ctypes", "_ctypes"):
            try:
                importlib.import_module(name)
            except Exception as exc:
                self.probe[f"{name}_importable"] = False
                self.probe[f"{name}_import_error"] = str(exc)
            else:
                self.probe[f"{name}_importable"] = True

    def refresh_song(self):
        song = self.get_song()
        # Live may return a fresh wrapper for the same Song on every call.
        if self.song is None or self.song != song:
            self.song = song
            self.generation = uuid4().hex
            self._mixer_snapshots.clear()

    def dispatch(self, method, args):
        if not isinstance(args, dict):
            raise ValueError("Arguments must be an object")
        if method not in (*OPERATIONS, "batch", "undo_redo"):
            raise UnknownMethod(f"Unknown operation: {method}")
        self.refresh_song()
        args = args.copy()
        if "set_generation" in args and args.pop("set_generation") != self.generation:
            raise ValueError("The Live Set has changed; call read_set before using old indices")
        return getattr(self, method)(**args)

    def undo_redo(self, action):
        if action not in ("status", "undo", "redo"):
            raise ValueError("Expected status, undo or redo")
        song = self.song
        performed = False
        if action == "undo" and song.can_undo:
            song.undo()
            performed = True
        elif action == "redo" and song.can_redo:
            song.redo()
            performed = True
        if performed:
            # History can restore or remove tracks, scenes and devices.
            self.generation = uuid4().hex
        return {"action": action, "performed": performed, "can_undo": bool(song.can_undo),
                "can_redo": bool(song.can_redo), "set_generation": self.generation}

    @contextmanager
    def undo_step(self):
        song = self.song
        if self._undo_song is not None:
            if self._undo_song != song:
                raise ValueError("The Live Set changed during an undo step")
            yield  # The outer batch already owns the Live undo step.
            return
        song.begin_undo_step()
        self._undo_song = song
        try:
            yield
        finally:
            self._undo_song = None
            song.end_undo_step()

    def telemetry(self):
        self.refresh_song()
        return {**self.probe, "live_version": self.live_version, "set_generation": self.generation,
                **fields(self.app, "average_process_usage", "peak_process_usage")}

    def ping(self):
        return {"ok": True, **self.telemetry()}

    @staticmethod
    def track_summary(track):
        return fields(track, "name", "has_midi_input", "has_audio_input", "is_foldable",
                      "is_frozen", "can_be_frozen")

    def read_set(self):
        song = self.song
        return {
            **fields(song, "tempo", "signature_numerator", "signature_denominator", "is_playing",
                     "current_song_time", "scale_name", "scale_mode", "root_note"),
            "scenes": [{"index": i, "name": scene.name, "tempo": getattr(scene, "tempo", None),
                        "tempo_enabled": getattr(scene, "tempo_enabled", None),
                        "color_index": getattr(scene, "color_index", None)}
                        for i, scene in enumerate(song.scenes)],
            "tracks": [{"index": i, **self.track_summary(t)} for i, t in enumerate(song.tracks)],
            "return_tracks": [{"index": i, **self.track_summary(t)} for i, t in enumerate(song.return_tracks)],
            "set_generation": self.generation,
        }

    def track(self, track_index, track_type="track"):
        if track_type == "track":
            return indexed(self.song.tracks, track_index, "track_index")
        if track_type == "return":
            return indexed(self.song.return_tracks, track_index, "return track_index")
        if track_type == "master" and integer(track_index, "track_index", 0, 0) == 0:
            return self.song.master_track
        raise ValueError("track_type must be track, return, or master")

    @staticmethod
    def mixer_switches(track):
        return {**fields(track, "mute", "solo"), "arm": track.arm if track.can_be_armed else None}

    def find_tracks(self, query=None, kind=None, muted=None, soloed=None, armed=None):
        """Find regular tracks without traversing their clips or rack chains."""
        if query is not None and not isinstance(query, str):
            raise ValueError("query must be a string")
        query = query.casefold() if query is not None else ""
        if kind not in (None, "midi", "audio", "group"):
            raise ValueError("kind must be midi, audio or group")
        filters = {key: boolean(value, label) for key, label, value in
                   (("mute", "muted", muted), ("solo", "soloed", soloed), ("arm", "armed", armed))
                   if value is not None}
        tracks = self.song.tracks
        matches = []
        for index, track in enumerate(tracks):
            name = track.name
            if query not in name.casefold():
                continue
            track_kind = "group" if track.is_foldable else "midi" if track.has_midi_input else "audio"
            if kind is not None and kind != track_kind:
                continue
            switches = self.mixer_switches(track)
            # Non-armable tracks are unarmed, but report null for their unsupported switch.
            if any(bool(switches[key]) != value for key, value in filters.items()):
                continue
            device_names = [device.name for device in track.devices]
            matches.append({"index": index, "name": name, "kind": track_kind, "color_index": track.color_index,
                            **switches, "device_count": len(device_names), "device_names": device_names})
        return {"tracks": matches, "total_tracks": len(tracks), "set_generation": self.generation}

    def color_scenes(self, scene_indices, color_index):
        """Color each selected scene once, validating the entire list before opening an undo step."""
        if not isinstance(scene_indices, list):
            raise ValueError("scene_indices must be an array")
        color_index = integer(color_index, "color_index")
        scenes = self.song.scenes
        indices = list(dict.fromkeys(integer(i, "scene_index", 0, len(scenes) - 1) for i in scene_indices))
        if indices:
            with self.undo_step():
                for i in indices:
                    scenes[i].color_index = color_index
        return {"scene_indices": indices, "color_index": color_index, "updated_count": len(indices),
                "set_generation": self.generation}

    def edit_scene(self, action, scene_index=None, name=None, color_index=None, tempo=..., tempo_enabled=None):
        if tempo is not ... or tempo_enabled is not None:
            if action not in ("create", "rename", "color", "tempo"):
                raise ValueError(f"{action} does not accept scene tempo")
            if tempo_enabled is not None:
                boolean(tempo_enabled, "tempo_enabled")
            if tempo is None:
                if tempo_enabled:
                    raise ValueError("null tempo disables scene tempo")
                tempo_enabled = False
            elif tempo is not ...:
                tempo = number(tempo, "tempo")
                if tempo <= 0:
                    raise ValueError("tempo must be positive")
                if tempo_enabled is None:
                    tempo_enabled = True
        elif action == "tempo":
            raise ValueError("Provide tempo or tempo_enabled")
        song = self.song
        if action == "color" or color_index is not None:
            if action not in ("create", "rename", "color"):
                raise ValueError(f"{action} does not accept color_index")
            color_index = integer(color_index, "color_index")
        if name is not None:
            name = text(name, "name")
        if action == "create":
            index = -1 if scene_index is None else integer(scene_index, "scene_index", -1, len(song.scenes))
            scene_index = len(song.scenes) if index == -1 else index
            song.create_scene(index)
        elif action == "duplicate":
            song.duplicate_scene(integer(scene_index, "scene_index", 0, len(song.scenes) - 1))
            scene_index += 1
        elif action == "delete":
            integer(scene_index, "scene_index", 0, len(song.scenes) - 1)
            if name is not None:
                raise ValueError("delete does not accept a name")
            if len(song.scenes) == 1:
                raise ValueError("Cannot delete the last remaining scene")
            song.delete_scene(scene_index)
        elif action == "rename":
            indexed(song.scenes, scene_index, "scene_index").name = text(name, "name")
        elif action in ("color", "tempo"):
            indexed(song.scenes, scene_index, "scene_index")
            if name is not None:
                raise ValueError(f"{action} does not accept a name")
        else:
            raise ValueError(f"Unknown scene action: {action}")
        if action not in ("rename", "color", "tempo"):
            self.generation = uuid4().hex
        if action == "delete":
            return {"scene_index": scene_index, "deleted": True, "set_generation": self.generation}
        scene = song.scenes[scene_index]
        if name is not None and action != "rename":
            scene.name = name
        if color_index is not None:
            scene.color_index = color_index
        if tempo is not ... and tempo is not None and hasattr(scene, "tempo"):
            scene.tempo = tempo
        if tempo_enabled is not None and hasattr(scene, "tempo_enabled"):
            scene.tempo_enabled = tempo_enabled
        return {"scene_index": scene_index, "name": scene.name, "color_index": getattr(scene, "color_index", None),
                "tempo": getattr(scene, "tempo", None), "tempo_enabled": getattr(scene, "tempo_enabled", None),
                "set_generation": self.generation}

    def build_scene(self, tracks, scene_index=-1, name=None, color_index=None, tempo=...):
        """Build MIDI clips in empty slots; validate the whole request before writing."""
        song = self.song
        scene_index = integer(scene_index, "scene_index", -1, len(song.scenes) - 1)
        if name is not None:
            name = text(name, "name")
        if color_index is not None:
            color_index = integer(color_index, "color_index")
        if tempo is not ... and tempo is not None:
            tempo = positive(tempo, "tempo")
        plan = []
        seen = set()
        for entry in array(tracks, "tracks", 128):
            if (not isinstance(entry, dict) or not {"track_index", "length"} <= entry.keys()
                    or entry.keys() - {"track_index", "length", "name", "color_index", "notes", "envelopes"}):
                raise ValueError("Each track needs track_index and length; optional fields are name, color_index, "
                                 "notes and envelopes")
            index = entry["track_index"]
            track = self.track(index)
            if index in seen:
                raise ValueError(f"Duplicate track_index: {index}")
            seen.add(index)
            check_editable(track)
            if not track.has_midi_input or getattr(track, "is_foldable", False):
                raise ValueError(f"Track {index} does not support MIDI clips")
            if scene_index != -1 and indexed(track.clip_slots, scene_index, "clip_index").has_clip:
                raise ValueError(f"Session slot {scene_index} on track {index} already has a clip")
            clip_name = text(entry["name"], "name") if "name" in entry else None
            spec = self.midi_clip_spec(entry)
            envelopes = []
            for envelope in array(entry.get("envelopes", []), "envelopes", 128):
                if (not isinstance(envelope, dict) or not {"parameter", "steps"} <= envelope.keys()
                        or envelope.keys() - {"device_path", "parameter", "steps"}):
                    raise ValueError("Each envelope needs parameter and steps, with an optional device_path")
                param = self.envelope_parameter(track, envelope["parameter"], envelope.get("device_path"))
                values = self.envelope_steps(envelope["steps"], param)
                if not values:
                    raise ValueError("Each envelope requires at least one step")
                envelopes.append((param, values))
            plan.append((track, clip_name, spec, envelopes))

        with self.undo_step():
            if scene_index == -1:
                scene_index = self.edit_scene("create", name=name, color_index=color_index, tempo=tempo)["scene_index"]
            elif color_index is not None or name is not None:
                self.edit_scene("rename" if name is not None else "color", scene_index=scene_index,
                                name=name, color_index=color_index, tempo=tempo)
            elif tempo is not ...:
                self.edit_scene("tempo", scene_index=scene_index, tempo=tempo)
            for track, clip_name, spec, envelopes in plan:
                clip = self.create_midi_clip(track.clip_slots[scene_index], spec)
                if clip_name is not None:
                    clip.name = clip_name
                for param, values in envelopes:
                    self.replace_envelope(clip, param, clip.automation_envelope(param), values)
        return {"scene_index": scene_index, "name": song.scenes[scene_index].name, "clip_count": len(plan),
                "envelope_count": sum(len(entry[3]) for entry in plan), "set_generation": self.generation}

    def create_track(self, kind="midi", name=None):
        if kind not in ("midi", "audio"):
            raise ValueError("kind must be midi or audio")
        if name is not None:
            name = text(name, "name")
        song = self.song
        index = len(song.tracks)
        create = song.create_midi_track if kind == "midi" else song.create_audio_track
        create(-1)
        self.generation = uuid4().hex
        track = song.tracks[index]
        if name is not None:
            track.name = name
        return {"track_index": index, **self.track_summary(track), "set_generation": self.generation}

    def rename_track(self, track_index, name, track_type="track"):
        track = self.track(track_index, track_type)
        track.name = text(name, "name")
        return {"track_index": track_index, "track_type": track_type, "name": track.name}

    def edit_song(self, **options):
        settings = validated_settings(options, SONG_SETTINGS)
        for key, value in settings.items():
            setattr(self.song, key, value)
        return {**fields(self.song, *SONG_SETTINGS, "is_playing", "signature_numerator", "signature_denominator"),
                "set_generation": self.generation}

    @staticmethod
    def rack_chains(device):
        chains = list(device.chains)
        return chains + (list(device.return_chains) if device.can_have_drum_pads else [])

    def devices(self, container):
        result = []
        for i, device in enumerate(container.devices):
            info = {"index": i, **fields(device, "name", "class_name", "is_active")}
            if device.can_have_chains:
                chains = self.rack_chains(device)
                info["chains"] = [
                    {"index": j, "name": chain.name, "devices": self.devices(chain)}
                    for j, chain in enumerate(chains)
                ]
                if device.can_have_drum_pads:
                    info["drum_pads"] = []
                    for pad in device.drum_pads:
                        pad_chains = list(pad.chains)
                        info["drum_pads"].append({**fields(pad, "name", "note", "mute", "solo"),
                                                  "chain_indices": [chains.index(c) for c in pad_chains if c in chains]})
            result.append(info)
        return result

    def read_track(self, track_index, track_type="track"):
        track = self.track(track_index, track_type)
        mixer = track.mixer_device
        slots = []
        for i, slot in enumerate(track.clip_slots):
            clip = slot.clip if slot.has_clip else None
            slots.append({"index": i, "is_group_slot": slot.is_group_slot, "clip": None if clip is None else
                          fields(clip, "name", "is_midi_clip", "is_playing", "is_recording", "length")})
        return {
            "index": track_index, "track_type": track_type, **self.track_summary(track),
            "mixer": {"volume": mixer.volume.value, "pan": mixer.panning.value,
                      "mute": None if track_type == "master" else track.mute,
                      "solo": None if track_type == "master" else track.solo,
                      "arm": track.arm if track.can_be_armed else None,
                      "sends": [p.value for p in mixer.sends]},
            "clip_slots": slots, "devices": self.devices(track),
        }

    @staticmethod
    def clip(track, clip_index, arrangement=False):
        if boolean(arrangement, "arrangement"):
            return indexed(track.arrangement_clips, clip_index, "arrangement clip_index")
        slot = indexed(track.clip_slots, clip_index, "clip_index")
        if not slot.has_clip:
            raise ValueError(f"Session slot {clip_index} has no clip")
        return slot.clip

    @staticmethod
    def clip_settings(clip, options):
        settings = validated_settings(options, CLIP_SETTINGS)
        if "looping" in settings and clip.is_audio_clip and not clip.warping:
            del settings["looping"]  # Live cannot loop unwarped audio.
        applied = []

        def write(key):
            if key not in settings or not hasattr(clip, key):
                return
            try:
                setattr(clip, key, settings[key])
            except AttributeError:
                pass  # Unsupported by this clip.
            else:
                applied.append(key)

        write("looping")
        for start, end in (("loop_start", "loop_end"), ("start_marker", "end_marker")):
            # When shifting both bounds forward, extend the end before moving the start past it.
            if start in settings and end in settings and settings[start] >= getattr(clip, end, math.inf):
                start, end = end, start
            write(start)
            write(end)
        write("color_index")
        return fields(clip, *applied)

    def edit_clip(self, action, track_index, clip_index, **options):
        allowed = {"create": {"length", "name", "color_index", "notes"}, "duplicate": {"target_clip_index", "name"},
                   "rename": {"name", "arrangement"}, "delete": set(),
                   "settings": CLIP_SETTINGS.keys() | {"arrangement"}}
        if action not in allowed or options.keys() - allowed[action]:
            raise ValueError(f"Unknown clip action or incompatible arguments: {action}")
        name = text(options["name"], "name") if "name" in options else None
        track = self.track(track_index)
        check_editable(track)
        arrangement = options.pop("arrangement", False)
        result = {"track_index": track_index, "clip_index": clip_index, "arrangement": arrangement}
        if action in ("rename", "settings"):
            clip = self.clip(track, clip_index, arrangement)
            if action == "rename":
                clip.name = text(name, "name")
            else:
                result["settings"] = self.clip_settings(clip, options)
        else:
            slot = indexed(track.clip_slots, clip_index, "clip_index")
            if action == "create":
                if slot.has_clip:
                    raise ValueError(f"Session slot {clip_index} already has a clip")
                spec = self.midi_clip_spec(options)
                clip = self.create_midi_clip(slot, spec)
                if "notes" in options:
                    result["note_count"] = len(spec[2])
            else:
                if not slot.has_clip:
                    raise ValueError(f"Session slot {clip_index} has no clip")
                if action == "delete":
                    slot.delete_clip()
                    return {**result, "deleted": True}
                target_index = options.get("target_clip_index")
                target = indexed(track.clip_slots, target_index, "target_clip_index")
                slot.duplicate_clip_to(target)
                clip = target.clip
                result["clip_index"] = target_index
            if name is not None:
                clip.name = name
        return {**result, **fields(clip, "name", "length")}

    def midi_clip_spec(self, options):
        length = positive(options.get("length"), "length")
        color = integer(options["color_index"], "color_index") if "color_index" in options else None
        notes = tuple(self.live.Clip.MidiNoteSpecification(*self.note_values(n))
                      for n in array(options.get("notes", []), "notes", 8192))
        return length, color, notes

    @staticmethod
    def create_midi_clip(slot, spec):
        length, color, notes = spec
        slot.create_clip(length)
        clip = slot.clip
        if color is not None:
            clip.color_index = color
        if notes:
            clip.add_new_notes(notes)
        return clip

    @staticmethod
    def arrangement_clip_summary(clip):
        return fields(clip, "name", "start_time", "end_time", "length")

    def arrange_clip(self, track_index, clip_index, time):
        track = self.track(track_index)
        check_editable(track)
        source = self.clip(track, clip_index)
        time = number(time, "time", 0)
        before = tuple(track.arrangement_clips)
        clip = track.duplicate_clip_to_arrangement(source, time)
        if clip is None:
            # Some Live interfaces don't return the new clip from the native call.
            clips = [clip for clip in track.arrangement_clips if clip not in before and clip.start_time == time]
            if len(clips) != 1:
                raise RuntimeError("Live did not identify the copied clip; inspect the Arrangement before retrying")
            clip = clips[0]
        return self.arrangement_clip_summary(clip)

    def arrange_scene(self, scene_index, time, track_indices=None):
        indexed(self.song.scenes, scene_index, "scene_index")
        time = number(time, "time", 0)
        if track_indices is None:
            selected = enumerate(self.song.tracks)
        else:
            indices = dict.fromkeys(integer(i, "track_index") for i in array(track_indices, "track_indices", 128))
            selected = [(i, self.track(i)) for i in indices]
        populated, skipped, arranged = [], [], []
        for index, track in selected:
            slot = indexed(track.clip_slots, scene_index, "clip_index")
            if slot.is_group_slot or not slot.has_clip:
                skipped.append(index)
            else:
                check_editable(track)
                populated.append(index)
        if populated:
            with self.undo_step():
                for index in populated:
                    clip = self.arrange_clip(index, scene_index, time)
                    arranged.append({"track_index": index, "clip_name": clip["name"],
                                     "start_time": clip["start_time"], "end_time": clip["end_time"]})
        return {"scene_index": scene_index, "time": time, "arranged": arranged, "skipped_tracks": skipped,
                "set_generation": self.generation}

    def read_arrangement(self, track_index=None):
        tracks = enumerate(self.song.tracks) if track_index is None else [(track_index, self.track(track_index))]
        result = []
        for i, track in tracks:
            if getattr(track, "is_foldable", False):
                if track_index is not None:
                    result.append({"track_index": i, "name": track.name, "clips": []})
                continue
            clips = [{"index": j, **self.arrangement_clip_summary(clip)}
                     for j, clip in enumerate(track.arrangement_clips)]
            if clips or track_index is not None:
                result.append({"track_index": i, "name": track.name, "clips": clips})
        return {"tracks": result, **fields(self.song, *TRANSPORT_FIELDS), "set_generation": self.generation}

    def clear_arrangement(self, track_index=None):
        tracks = enumerate(self.song.tracks) if track_index is None else [(track_index, self.track(track_index))]
        deleted = 0
        cleared = []
        for i, track in tracks:
            if getattr(track, "is_foldable", False):
                continue
            clips = list(track.arrangement_clips)
            if not clips:
                continue
            check_editable(track)
            for clip in clips:
                track.delete_clip(clip)
                deleted += 1
            cleared.append({"track_index": i, "name": track.name, "deleted_clips": len(clips)})
        return {"deleted_clips": deleted, "tracks_cleared": cleared, "set_generation": self.generation}

    def cue_points(self, action, cue_index=None, name=None, time=None, new_name=None):
        """Use index or exact name for existing cues; create at time or the stopped playhead."""
        if action not in ("read", "jump", "create", "delete", "rename"):
            raise ValueError(f"Unknown cue point action: {action}")
        if ((action == "read" and any(v is not None for v in (cue_index, name, time, new_name)))
                or (action == "create" and cue_index is not None)
                or (action != "create" and time is not None)
                or (action != "rename" and new_name is not None)):
            raise ValueError(f"Incompatible arguments for cue point {action}")
        song = self.song
        try:
            cues = list(song.cue_points)
        except (AttributeError, NotImplementedError) as exc:
            raise ValueError("Live does not expose Arrangement cue points") from exc
        if action == "read":
            return {"cue_points": [{"index": i, **fields(cue, "name", "time")} for i, cue in enumerate(cues)],
                    "set_generation": self.generation}

        if name is not None:
            name = text(name, "name")
        if action == "create":
            if time is not None:
                time = number(time, "time", 0)
            with self.undo_step():
                index, cue = self.toggle_cue(cues, time)
                if name is not None:
                    self.rename_cue(cue, name)
        else:
            if (cue_index is None) == (name is None):
                raise ValueError("Specify exactly one of cue_index or name")
            if cue_index is not None:
                index = integer(cue_index, "cue_index")
                if index >= len(cues):
                    raise ValueError(f"Cue point at index {index} was not found")
                cue = cues[index]
            else:
                matches = [(i, cue) for i, cue in enumerate(cues) if cue.name == name]
                if not matches:
                    raise ValueError(f"Cue point {name!r} was not found")
                if len(matches) > 1:
                    raise ValueError(f"Cue point name {name!r} is ambiguous; use cue_index")
                index, cue = matches[0]

            if action == "jump":
                try:
                    jump = getattr(cue, "jump", None)
                    if callable(jump):
                        jump()
                    else:
                        song.current_song_time = cue.time
                except (AttributeError, NotImplementedError) as exc:
                    raise ValueError("Live does not support jumping to this cue point") from exc
            elif action == "rename":
                self.rename_cue(cue, text(new_name, "new_name"))
            else:
                deleted = {"index": index, **fields(cue, "name", "time"), "deleted": True}
                with self.undo_step():
                    self.toggle_cue(cues, cue.time, delete=True)
                return {**deleted, "set_generation": self.generation}
        return {"index": index, **fields(cue, "name", "time"), "set_generation": self.generation}

    @staticmethod
    def rename_cue(cue, name):
        try:
            cue.name = name
        except (AttributeError, NotImplementedError) as exc:
            raise ValueError("Live does not support renaming this cue point") from exc

    def toggle_cue(self, cues, time, *, delete=False):
        song = self.song
        toggle = getattr(song, "set_or_delete_cue", None)
        if not callable(toggle):
            raise ValueError("Live does not support set_or_delete_cue")
        if song.is_playing:
            raise ValueError("Stop Live playback before creating or deleting cue points")
        previous = song.current_song_time
        target = previous if time is None else time
        before = {cue.time for cue in cues}
        if not delete and target in before:
            raise ValueError(f"A cue point already exists at {target} beats")
        try:
            if target != previous:
                song.current_song_time = target
            position = song.current_song_time
            if not math.isclose(position, target, rel_tol=0, abs_tol=1e-6):
                raise ValueError(f"Live could not position the playhead at {target} beats")
            selected = getattr(song, "is_cue_point_selected", None)
            if ((position in before) != delete or (delete and position != target)
                    or (callable(selected) and bool(selected()) != delete)):
                raise ValueError("Live is not at the expected cue position; no cue was changed")
            try:
                toggle()
            finally:
                after = list(song.cue_points)
                times = {cue.time for cue in after}
                if times != before or len(after) != len(cues):
                    self.generation = uuid4().hex
            expected = before - {target} if delete else before | {position}
            if times != expected or len(after) != len(cues) + (-1 if delete else 1):
                raise ValueError("Live did not make the expected cue change; read cue_points before retrying")
            if not delete:
                return next((i, cue) for i, cue in enumerate(after) if cue.time == position)
        except (AttributeError, NotImplementedError) as exc:
            raise ValueError("Live does not support setting or deleting cue points at the playhead") from exc
        finally:
            if song.current_song_time != previous:
                song.current_song_time = previous

    def read_meters(self, track_indices=None, include_returns=True, include_master=True):
        include_returns = boolean(include_returns, "include_returns")
        include_master = boolean(include_master, "include_master")
        if track_indices is None:
            selected = list(enumerate(self.song.tracks))
        else:
            selected = [(integer(i, "track_index", 0), self.track(integer(i, "track_index", 0)))
                        for i in array(track_indices, "track_indices", 128)]

        def safe_meter(track, attr, default=0.0):
            try:
                val = getattr(track, attr, default)
                return float(default if val is None else val)
            except Exception:
                return float(default)

        def meter_entry(track_type, idx, track):
            left = safe_meter(track, "output_meter_left")
            right = safe_meter(track, "output_meter_right")
            level = safe_meter(track, "output_meter_level", max(left, right))
            return {
                "track_type": track_type,
                "track_index": idx,
                "name": track.name,
                "mute": None if track_type == "master" else getattr(track, "mute", None),
                "left": left,
                "right": right,
                "level": level,
            }

        meters = [meter_entry("track", i, tr) for i, tr in selected]
        if include_returns:
            meters.extend(meter_entry("return", i, tr) for i, tr in enumerate(self.song.return_tracks))
        if include_master:
            meters.append(meter_entry("master", 0, self.song.master_track))
        return {"meters": meters, "is_playing": self.song.is_playing, "set_generation": self.generation}

    @staticmethod
    def note_region(region):
        if not isinstance(region, dict) or not {"start_time", "time_span"} <= region.keys() <= {
            "pitch", "pitch_span", "start_time", "time_span"
        }:
            raise ValueError("region needs start_time and time_span; pitch and pitch_span are optional")
        pitch = integer(region.get("pitch", 0), "pitch", 0, 127)
        span = integer(region.get("pitch_span", 128 - pitch), "pitch_span", 1, 128 - pitch)
        start = number(region["start_time"], "start_time")
        duration = number(region["time_span"], "time_span", 0)
        if duration <= 0 or not math.isfinite(start + duration) or start + duration <= start:
            raise ValueError("The region needs a positive, finite time span")
        return pitch, span, start, duration

    def read_clip(self, track_index, clip_index, arrangement=False, region=None, include_notes=True, envelope=None):
        track = self.track(track_index)
        clip = self.clip(track, clip_index, arrangement)
        result = fields(clip, "name", "is_midi_clip", "is_audio_clip", "is_playing", "is_recording",
                        "start_time", "end_time", "start_marker", "end_marker", "length", "looping",
                        "loop_start", "loop_end", "signature_numerator", "signature_denominator", "has_envelopes")
        result["timing_unit"] = "beats" if clip.is_midi_clip or clip.warping else "seconds"
        if boolean(include_notes, "include_notes") and clip.is_midi_clip:
            notes = (clip.get_all_notes_extended() if region is None else
                     clip.get_notes_extended(*self.note_region(region)))
            result["notes"] = [fields(n, "note_id", *NOTE_FIELDS) for n in notes]
        if envelope is not None:
            if arrangement:
                raise ValueError("Clip envelope access is Session-only")
            if not isinstance(envelope, dict):
                raise ValueError("envelope must be a parameter selector object")
            parameter = self.envelope_parameter(track, **envelope)
            result["envelope_exists"] = clip.automation_envelope(parameter) is not None
        return result

    @staticmethod
    def device_location(track, device_path):
        path = array(device_path, "device_path", 31)
        if len(path) % 2 != 1:
            raise ValueError("device_path must alternate device and chain indices, ending in a device index")
        container = track
        for i in range(0, len(path), 2):
            device = indexed(container.devices, path[i], "device index")
            if i + 1 == len(path):
                return container, path[i], device
            if not device.can_have_chains:
                raise ValueError(f"{device.name!r} is not a rack")
            container = indexed(Operations.rack_chains(device), path[i + 1], "chain index")

    @staticmethod
    def device(track, device_path):
        return Operations.device_location(track, device_path)[2]

    def delete_device(self, track_index, device_path, track_type="track"):
        track = self.track(track_index, track_type)
        check_editable(track)
        container, index, _ = self.device_location(track, device_path)
        container.delete_device(index)
        # A deletion can shift every subsequent index in this container.
        self.generation = uuid4().hex
        return {"devices": self.devices(track), "set_generation": self.generation}

    @staticmethod
    def parameter_entry(device, selector):
        parameters = device.parameters
        if isinstance(selector, str):
            if not selector:
                raise ValueError("Parameter name cannot be empty")
            matches = [(i, p) for i, p in enumerate(parameters) if selector in (p.name, p.original_name)]
            if len(matches) != 1:
                raise ValueError(f"Parameter {selector!r} was not found uniquely; use its index")
            return matches[0]
        return selector, indexed(parameters, selector, "parameter index")

    @staticmethod
    def parameter(device, selector):
        return Operations.parameter_entry(device, selector)[1]

    def read_device(self, track_index, device_path, track_type="track"):
        device = self.device(self.track(track_index, track_type), device_path)
        parameters = []
        for i, param in enumerate(device.parameters):
            info = fields(param, "name", "value", "min", "max", "is_quantized", "is_enabled")
            formatted = value_string(param, info["value"])
            parameters.append({"index": i, **info, "str_for_value": formatted, "value_string": formatted})
        return {**fields(device, "name", "class_name", "is_active"), "parameters": parameters}

    def track_chain_summary(self, track_index, track_type="track"):
        """Summarize top-level devices, keeping Live's original parameter indices."""
        track = self.track(track_index, track_type)
        devices = []
        for i, device in enumerate(track.devices):
            key, fallback = [], []
            for j, param in enumerate(device.parameters):
                name = param.name
                original = getattr(param, "original_name", name)
                names = {re.sub(r"[\W_]+", " ", label.casefold()).strip() for label in (name, original)}
                if "device on" in names:
                    continue
                entry = (j, name, param)
                if any(KEY_PARAMETER.search(label) for label in names):
                    key.append(entry)
                    if len(key) == 8:
                        break
                elif len(fallback) < 4:
                    fallback.append(entry)
            parameters = []
            for j, name, param in key or fallback:
                value = param.value
                parameters.append({"index": j, "name": name, "value": value, "display": value_string(param, value)})
            devices.append({"index": i, **fields(device, "name", "class_name"), "enabled": bool(device.is_active),
                            "key_params": parameters})
        return {"track_index": track_index, "track_type": track_type, "track_name": track.name,
                "devices": devices, "set_generation": self.generation}

    @staticmethod
    def note_values(note):
        if not isinstance(note, dict) or not {"pitch", "start_time", "duration"} <= note.keys() <= set(NOTE_FIELDS):
            raise ValueError("Each note needs pitch, start_time and duration; only MIDI note fields are accepted")
        duration = number(note["duration"], "duration", 0)
        start = number(note["start_time"], "start_time")
        if duration <= 0 or not math.isfinite(start + duration) or start + duration <= start:
            raise ValueError("Note duration must be positive and finite at the given start time")
        return (integer(note["pitch"], "pitch", 0, 127), start, duration,
                number(note.get("velocity", 100), "velocity", 1, 127), boolean(note.get("mute", False), "mute"),
                number(note.get("probability", 1), "probability", 0, 1),
                number(note.get("velocity_deviation", 0), "velocity_deviation", -127, 127),
                number(note.get("release_velocity", 64), "release_velocity", 0, 127))

    def edit_notes(self, track_index, clip_index, mode, notes, pitch=None, region=None, arrangement=False):
        track = self.track(track_index)
        check_editable(track)
        clip = self.clip(track, clip_index, arrangement)
        if not clip.is_midi_clip:
            raise ValueError("Note editing requires a MIDI clip")
        values = [self.note_values(n) for n in array(notes, "notes", 8192)]
        remove = None
        if mode == "replace_region" and pitch is None:
            p, span, t, duration = self.note_region(region)
            if any(not (p <= n[0] < p + span and t <= n[1] < t + duration) for n in values):
                raise ValueError("All replacement note starts must be inside the pitch/time region")
            remove = p, span, t, duration
        elif mode in ("replace_pitch", "replace_all") and region is None:
            if mode == "replace_pitch":
                p, span = integer(pitch, "pitch", 0, 127), 1
                if any(n[0] != p for n in values):
                    raise ValueError("All replacement notes must match pitch")
            elif pitch is None:
                p, span = 0, 128
            else:
                raise ValueError("replace_all does not accept pitch")
            # Derive the removal range from actual note starts, including notes outside the loop/markers.
            starts = [n.start_time for n in clip.get_all_notes_extended() if p <= n.pitch < p + span]
            if starts:
                start = min(starts)
                remove = p, span, start, max(starts) - start + 1.0
        elif not (mode == "append" and pitch is None and region is None):
            raise ValueError("Invalid edit_notes mode or incompatible pitch/region arguments")
        specs = tuple(self.live.Clip.MidiNoteSpecification(*n) for n in values)
        if remove is not None:
            clip.remove_notes_extended(*remove)
        ids = list(clip.add_new_notes(specs)) if specs else []
        return {"mode": mode, "added": len(ids), "note_ids": ids}

    def envelope_parameter(self, track, parameter, device_path=None):
        if device_path is not None:
            return self.parameter(self.device(track, device_path), parameter)
        mixer = track.mixer_device
        if parameter in ("volume", "pan"):
            return mixer.volume if parameter == "volume" else mixer.panning
        if isinstance(parameter, str) and parameter.startswith("send:"):
            return indexed(mixer.sends, int(parameter[5:]), "send index")
        raise ValueError("Specify a device_path, or select mixer volume, pan, or send:<index>")

    def edit_envelopes(self, track_index, clip_index, mode, parameter, device_path=None, times=None, steps=None,
                       event_range=None, ramps=None):
        track = self.track(track_index)
        clip = self.clip(track, clip_index)
        param = self.envelope_parameter(track, parameter, device_path)
        envelope = clip.automation_envelope(param)
        if mode == "read" and steps is None and ramps is None:
            samples = [] if times is None else [number(t, "sample time") for t in array(times, "times", 1024)]
            result = {"exists": envelope is not None, "samples": [] if envelope is None else
                      [{"time": t, "value": envelope.value_at_time(t)} for t in samples]}
            if event_range is not None:
                if not isinstance(event_range, dict) or event_range.keys() != {"start_time", "end_time"}:
                    raise ValueError("event_range requires start_time and end_time")
                start, end = (number(event_range[k], k) for k in ("start_time", "end_time"))
                if end <= start:
                    raise ValueError("event_range end_time must be after start_time")
                result["events"] = [] if envelope is None else [
                    fields(event, "time", "value") for event in envelope.events_in_range(start, end)
                ]
            return result
        check_editable(track)
        if mode == "clear" and times is None and steps is None and event_range is None and ramps is None:
            if envelope is not None:
                clip.clear_envelope(param)
            return {"exists": False}
        if mode != "replace" or times is not None or event_range is not None:
            raise ValueError("Invalid envelope mode or incompatible read/replace arguments")
        values = self.envelope_steps([] if steps is None else steps, param)
        for ramp in [] if ramps is None else array(ramps, "ramps", 64):
            extend_envelope_ramp(values, ramp, param)
        if not values:
            raise ValueError("replace requires at least one step or ramp; use clear to remove an envelope")
        self.replace_envelope(clip, param, envelope, values)
        return {"exists": True, "steps": len(values)}

    @staticmethod
    def envelope_steps(steps, param):
        values = []
        for step in array(steps, "steps", ENVELOPE_STEP_LIMIT):
            if not isinstance(step, dict) or step.keys() != {"time", "duration", "value"}:
                raise ValueError("Each step needs time, duration and value")
            t = number(step["time"], "time")
            duration = number(step["duration"], "duration", 0)
            if duration <= 0 or not math.isfinite(t + duration) or t + duration <= t:
                raise ValueError("Each step needs a positive, finite duration")
            values.append((t, duration, number(step["value"], param.name, param.min, param.max)))
        return values

    @staticmethod
    def replace_envelope(clip, param, envelope, values):
        if envelope is not None:
            clip.clear_envelope(param)
        envelope = clip.automation_envelope(param)
        if envelope is None:
            envelope = clip.create_automation_envelope(param)
        for t, duration, value in values:
            envelope.insert_step(t, duration, value)

    def edit_device(self, track_index, device_path, changes=None, enabled=None, track_type="track"):
        track = self.track(track_index, track_type)
        check_editable(track)
        device = self.device(track, device_path)
        writes = []
        for change in [] if changes is None else array(changes, "changes", 256):
            if not isinstance(change, dict) or change.keys() not in ({"parameter", "value"}, {"parameter", "display_value"}):
                raise ValueError("Each change needs parameter and exactly one of value or display_value")
            index, param = self.parameter_entry(device, change["parameter"])
            if "display_value" in change:
                value = display_edit_value(param, change["display_value"])
                expected_text = value_string(param, value)
            else:
                value, expected_text = edit_value(param, change["value"]), None
            writes.append((index, param, value, expected_text))
        activation = None
        if enabled is not None:
            param = self.parameter(device, 0)
            if param.original_name != "Device On":
                raise ValueError("The first parameter is not Device On; use an explicit parameter selector")
            value = param.max if boolean(enabled, "enabled") else param.min
            activation = (0, param, edit_value(param, value), None)
        if not writes and activation is None:
            raise ValueError("Specify changes or enabled")
        if activation is not None and enabled:
            writes.insert(0, activation)
        elif activation is not None:
            writes.append(activation)
        results = []
        for index, param, value, expected_text in writes:
            before = param.value
            before_text = value_string(param, before)
            param.value = value
            actual = param.value
            actual_text = value_string(param, actual)
            verified = (math.isclose(actual, value, rel_tol=1e-6, abs_tol=1e-7) if expected_text is None
                        else actual_text.strip().casefold() == expected_text.strip().casefold())
            results.append({"index": index, "name": param.name, "before": before, "before_text": before_text,
                            "value": actual, "text": actual_text, "value_string": actual_text, "verified": verified})
        return {"parameters": results, "is_active": device.is_active}

    def edit_mixer(self, track_index, track_type="track", volume=None, gain=None, pan=None,
                   mute=None, solo=None, arm=None, sends=None):
        track = self.track(track_index, track_type)
        mixer = track.mixer_device
        if volume is not None and gain is not None:
            raise ValueError("gain is an alias for volume; specify only one")
        writes, switches = [], []
        for param, value in ((mixer.volume, volume if gain is None else gain), (mixer.panning, pan)):
            if value is not None:
                writes.append((param, edit_value(param, value)))
        for key, value in (("mute", mute), ("solo", solo), ("arm", arm)):
            if value is not None:
                if track_type == "master" or (key == "arm" and not track.can_be_armed):
                    raise ValueError(f"This track does not support {key}")
                switches.append((key, boolean(value, key)))
        for send in [] if sends is None else array(sends, "sends", 64):
            if not isinstance(send, dict) or send.keys() != {"index", "value"}:
                raise ValueError("Each send needs index and value")
            param = indexed(mixer.sends, send["index"], "send index")
            writes.append((param, edit_value(param, send["value"])))
        if not writes and not switches:
            raise ValueError("Specify at least one mixer control to edit")
        for param, value in writes:
            param.value = value
        for key, value in switches:
            setattr(track, key, value)
        return {"parameters": [{"name": p.name, "value": p.value} for p, _ in writes],
                "switches": {key: getattr(track, key) for key, _ in switches}}

    def snapshot_mixer(self, action, name="default"):
        """Keep named regular-track mixer snapshots for the current Set only."""
        if action not in ("save", "restore", "list", "delete"):
            raise ValueError("Expected save, restore, list or delete")
        name = text(name, "name")
        snapshots = self._mixer_snapshots
        track_count = 0
        if action == "save":
            snapshot = [(track, self.mixer_switches(track)) for track in self.song.tracks]
            snapshots[name] = snapshot
            track_count = len(snapshot)
        elif action in ("restore", "delete"):
            if name not in snapshots:
                raise ValueError(f"Mixer snapshot {name!r} does not exist")
            snapshot = snapshots[name]
            track_count = len(snapshot)
            if action == "delete":
                del snapshots[name]
            else:
                tracks = tuple(self.song.tracks)
                # Live wrappers compare by object identity even when their Python wrappers differ.
                if len(tracks) != track_count or any(track != saved for track, (saved, _) in zip(tracks, snapshot)):
                    raise ValueError("Track layout changed since the mixer snapshot was saved")
                writes = []
                for track, (_, target) in zip(tracks, snapshot):
                    current = self.mixer_switches(track)
                    if (current["arm"] is None) != (target["arm"] is None):
                        raise ValueError(f"Arm availability changed for track {track.name!r}")
                    writes.extend((track, key, value) for key, value in target.items() if value != current[key])
                with self.undo_step():
                    # Release old switches before setting new ones (notably record arm).
                    for track, key, value in sorted(writes, key=lambda write: write[2]):
                        setattr(track, key, value)
        return {"action": action, "name": name, "track_count": track_count, "snapshots": sorted(snapshots),
                "set_generation": self.generation}

    def playback(self, action, track_index=None, clip_index=None, scene_index=None, quantized=True):
        if action == "play":
            self.song.start_playing()
        elif action == "stop":
            self.song.stop_playing()
        elif action == "play_scene":
            indexed(self.song.scenes, scene_index, "scene_index").fire()
        elif action in ("play_clip", "stop_clip"):
            track = self.track(track_index)
            slot = indexed(track.clip_slots, clip_index, "clip_index")
            if not slot.has_clip:
                raise ValueError("Session slot has no clip; refusing to fire an empty slot")
            (slot.fire if action == "play_clip" else slot.stop)()
        elif action == "stop_all_clips":
            self.song.stop_all_clips(boolean(quantized, "quantized"))
        else:
            raise ValueError(f"Unknown playback action: {action}")
        return {"action": action}

    def browser_root(self, scope):
        if scope not in BROWSER_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(BROWSER_SCOPES)}")
        return getattr(self.app.browser, scope)

    def library_search(self, scope, query, limit=25, max_depth=5, path=None):
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a nonempty string")
        limit = integer(limit, "limit", 1, 100)
        max_depth = integer(max_depth, "max_depth", 1, 12)
        path = [] if path is None else array(path, "path", 16)
        deadline = monotonic() + 0.5
        root, root_path = self.browser_root(scope), []
        if path:
            root, root_path = self.browser_item(root, path, deadline=deadline)
        stack = [(iter(root.iter_children), root_path, 1)]
        matches, visited = [], 0
        query = query.strip().casefold()
        while stack and visited < 4096 and len(matches) < limit and monotonic() < deadline:
            items, parent_path, depth = stack[-1]
            item = next(items, None)
            if item is None:
                stack.pop()
                continue
            visited += 1
            item_path = parent_path + [item.name]
            if item.is_loadable and query in item.name.casefold():
                matches.append({"name": item.name, "uri": item.uri, "path": item_path, "is_device": item.is_device})
            if depth < max_depth and item.is_folder:
                stack.append((iter(item.iter_children), item_path, depth + 1))
        return {"scope": scope, "items": matches, "truncated": bool(stack), "visited": visited}

    @staticmethod
    def browser_item(root, path, uri=None, *, deadline):
        if not path or any(not isinstance(name, str) or not name for name in path):
            raise ValueError("path must contain exact Browser item names relative to scope")
        for i, name in enumerate(path):
            found = None
            for j, item in enumerate(root.iter_children):
                if j >= 4096 or monotonic() >= deadline:
                    raise ValueError("Browser path lookup exceeded the scan limit; use a smaller scope")
                if item.name != name or (uri is not None and i == len(path) - 1 and item.uri != uri):
                    continue
                if found is not None:
                    raise ValueError(f"Browser path component is ambiguous: {name!r}")
                found = item
            if found is None:
                raise ValueError(f"Browser path component not found: {name!r}")
            root = found
        return root, path

    def load_preset(self, track_index=None, scope=None, path=None, uri=None, track_type="track"):
        if track_type == "master" and track_index is None:
            track_index = 0
        track = self.track(track_index, track_type)  # Never auto-create a track (Wine default MIDI track crash).
        check_editable(track)
        if track.is_foldable:
            raise ValueError("Select an audio or MIDI track, not a group track")
        item, _ = self.browser_item(self.browser_root(scope), array(path, "path", 16), uri,
                                    deadline=monotonic() + 0.5)
        if not item.is_loadable or (not item.is_device and not item.name.lower().endswith((".adg", ".adv", ".amxd"))):
            raise ValueError("Only loadable device/preset items can be loaded onto a track")
        if scope in ("drums", "sounds", "instruments", "midi_effects") and not track.has_midi_input:
            raise ValueError("This Browser scope requires a MIDI target track")
        browser, view = self.app.browser, self.song.view
        # The installed browser also uses Live object equality to detect an empty target.
        if browser.hotswap_target != None:  # noqa: E711
            raise ValueError("Exit Browser Hot-Swap mode before loading a preset onto a track")
        previous = view.selected_track
        view.selected_track = track
        try:
            browser.load_item(item)
        finally:
            view.selected_track = previous
        return {"track_index": track_index, "name": item.name, "uri": item.uri}

    def refresh_control_surfaces(self, name=None, slot=None, rehandshake=True):
        """Re-trigger port_settings_changed / refresh_state on loaded Control Surfaces (e.g. Push 1 after power-cycle)."""
        rehandshake = boolean(rehandshake, "rehandshake")
        if name is not None:
            name = text(name, "name")
        if slot is not None:
            slot = integer(slot, "slot", 0, 15)
        surfaces = getattr(self.app, "control_surfaces", ()) or ()
        results = []
        for idx, cs in enumerate(surfaces):
            if cs is None:
                continue
            cls_name = type(cs).__name__
            if cls_name in ("AbletonMCP", "FabricAbleton"):
                continue
            if slot is not None and idx != slot:
                continue
            if name is not None and name.lower() not in cls_name.lower():
                continue
            actions = []
            errors = []
            if rehandshake and hasattr(cs, "port_settings_changed"):
                try:
                    cs.port_settings_changed()
                    actions.append("port_settings_changed")
                except Exception as exc:
                    errors.append(f"port_settings_changed: {exc}")
            if hasattr(cs, "refresh_state"):
                try:
                    cs.refresh_state()
                    actions.append("refresh_state")
                except Exception as exc:
                    errors.append(f"refresh_state: {exc}")
            if hasattr(cs, "request_rebuild_midi_map"):
                try:
                    cs.request_rebuild_midi_map()
                    actions.append("request_rebuild_midi_map")
                except Exception as exc:
                    errors.append(f"request_rebuild_midi_map: {exc}")
            entry = {"slot": idx, "class": cls_name, "actions": actions}
            if errors:
                entry["errors"] = errors
            results.append(entry)
        return {"surfaces": results, "count": len(results)}

    def batch(self, ops):
        ops = array(ops, "ops", 64)
        if not ops:
            raise ValueError("batch requires at least one operation")
        for op in ops:
            if (not isinstance(op, dict) or "method" not in op or op.keys() - {"method", "params"}
                    or op["method"] not in OPERATIONS or not isinstance(op.get("params", {}), dict)):
                raise ValueError("Each op needs a supported non-batch method and optional params object")
        results = []
        with self.undo_step():
            for op in ops:
                method = op["method"]
                try:
                    result = self.dispatch(method, op.get("params", {}))
                except Exception as exc:
                    results.append({"method": method, "error": str(exc) or type(exc).__name__})
                else:
                    results.append({"method": method, "result": result})
        return {"results": results}
