"""Unit tests for deterministic transition and arrangement seam helpers."""

import math
import unittest
from types import SimpleNamespace as NS

from test_ableton_mcp import FakeLive, Operations

from lib.transitions import (
    ENVELOPE_STEP_LIMIT,
    MIDI_NOTE_LIMIT,
    apply_pre_drop_void,
    build_envelope_ramp,
    build_reverb_throw_steps,
    build_snare_roll,
)


class EnvelopeRampTests(unittest.TestCase):
    def test_curves_boundaries_contiguity_and_operations_compatibility(self):
        param = NS(name="Dry/Wet", min=0.0, max=1.0)
        for curve in ("linear", "ease", "exp_in", "exp_out"):
            with self.subTest(curve=curve):
                steps = build_envelope_ramp(12.0, 16.0, 0.1, 0.9, steps=24, curve=curve)
                self.assertEqual(len(steps), 24)
                self.assertEqual(steps[0]["time"], 12.0)
                self.assertEqual(steps[0]["value"], 0.1)
                self.assertEqual(steps[-1]["value"], 0.9)
                self.assertAlmostEqual(steps[-1]["time"] + steps[-1]["duration"], 16.0, places=12)
                for prev, curr in zip(steps, steps[1:]):
                    self.assertEqual(set(curr.keys()), {"time", "duration", "value"})
                    self.assertAlmostEqual(prev["time"] + prev["duration"], curr["time"], places=12)
                    self.assertGreater(curr["value"], prev["value"])
                # Verify direct compatibility with Live Remote Script envelope step validation.
                validated = Operations.envelope_steps(steps, param)
                self.assertEqual(len(validated), 24)

    def test_curve_shapes_and_descending_ramps(self):
        # With 5 steps, index 2 is exact normalized midpoint x = 0.5.
        linear = build_envelope_ramp(0.0, 4.0, 0.0, 1.0, steps=5, curve="linear")
        ease = build_envelope_ramp(0.0, 4.0, 0.0, 1.0, steps=5, curve="ease")
        exp_in = build_envelope_ramp(0.0, 4.0, 0.0, 1.0, steps=5, curve="exp_in")
        exp_out = build_envelope_ramp(0.0, 4.0, 0.0, 1.0, steps=5, curve="exp_out")

        self.assertAlmostEqual(linear[2]["value"], 0.5, places=12)
        self.assertAlmostEqual(ease[2]["value"], 0.5, places=12)
        self.assertLess(exp_in[2]["value"], 0.25)
        self.assertGreater(exp_out[2]["value"], 0.75)
        # Exact exp_in / exp_out complementary symmetry: f_in(x) + f_out(1 - x) == 1.
        for idx in range(5):
            self.assertAlmostEqual(exp_in[idx]["value"] + exp_out[4 - idx]["value"], 1.0, places=12)

        # Ease accelerates slower than linear in first half and faster toward midpoint.
        self.assertLess(ease[1]["value"], linear[1]["value"])
        self.assertGreater(ease[3]["value"], linear[3]["value"])

        # Descending and flat ramps.
        duck = build_envelope_ramp(14.0, 16.0, 0.0, -1.0, steps=8, curve="ease")
        self.assertEqual(duck[0]["value"], 0.0)
        self.assertEqual(duck[-1]["value"], -1.0)
        for prev, curr in zip(duck, duck[1:]):
            self.assertLess(curr["value"], prev["value"])

        flat = build_envelope_ramp(-2.0, 0.0, 0.5, 0.5, steps=2, curve="linear")
        self.assertEqual(flat, [
            {"time": -2.0, "duration": 1.0, "value": 0.5},
            {"time": -1.0, "duration": 1.0, "value": 0.5},
        ])

        max_steps = build_envelope_ramp(0.0, 16.0, 0.0, 1.0, steps=ENVELOPE_STEP_LIMIT, curve="linear")
        self.assertEqual(len(max_steps), ENVELOPE_STEP_LIMIT)

    def test_rejects_invalid_ramp_parameters(self):
        cases = [
            ((4.0, 4.0, 0.0, 1.0), {}, "greater than start_time"),
            ((5.0, 4.0, 0.0, 1.0), {}, "greater than start_time"),
            ((float("nan"), 4.0, 0.0, 1.0), {}, "finite"),
            ((0.0, float("inf"), 0.0, 1.0), {}, "finite"),
            ((True, 4.0, 0.0, 1.0), {}, "finite"),
            ((0.0, 4.0, False, 1.0), {}, "finite"),
            ((0.0, 4.0, 0.0, float("-inf")), {}, "finite"),
            ((0.0, 4.0, 0.0, 1.0), {"steps": 1}, "steps must be >= 2"),
            ((0.0, 4.0, 0.0, 1.0), {"steps": 0}, "steps must be >= 2"),
            ((0.0, 4.0, 0.0, 1.0), {"steps": ENVELOPE_STEP_LIMIT + 1}, "steps must be <= 1024"),
            ((0.0, 4.0, 0.0, 1.0), {"steps": 24.0}, "integer"),
            ((0.0, 4.0, 0.0, 1.0), {"steps": True}, "integer"),
            ((0.0, 4.0, 0.0, 1.0), {"curve": "cubic"}, "curve must be one of"),
            ((0.0, 4.0, 0.0, 1.0), {"curve": None}, "curve must be one of"),
        ]
        for args, kwargs, pattern in cases:
            with self.subTest(args=args, kwargs=kwargs), self.assertRaisesRegex(ValueError, pattern):
                build_envelope_ramp(*args, **kwargs)

    def test_large_finite_values_and_unrepresentable_step_grid(self):
        ramp = build_envelope_ramp(0, 1e308, -1e308, 1e308, steps=5, curve="linear")
        self.assertEqual(ramp[2]["value"], 0)
        self.assertEqual(len(Operations.envelope_steps(ramp, NS(name="Wide", min=-1e308, max=1e308))), 5)
        with self.assertRaisesRegex(ValueError, "positive, finite durations"):
            build_envelope_ramp(1, math.nextafter(1, math.inf), 0, 1)
        with self.assertRaisesRegex(ValueError, "finite number"):
            build_envelope_ramp(0, 1, 0, 10 ** 400)


class PreDropVoidTests(unittest.TestCase):
    def test_trims_sustaining_tails_removes_void_notes_and_preserves_keep_pitches(self):
        original = [
            # Ends strictly before void -> untouched.
            {"pitch": 36, "start_time": 12.0, "duration": 1.0, "velocity": 118},
            # Ends exactly at void_start_beat (14.0) -> untouched.
            {"pitch": 36, "start_time": 13.0, "duration": 1.0, "velocity": 118},
            # Sustains across void_start_beat (12.0..16.0) -> trimmed to 12.0..14.0, note_id stripped.
            {"note_id": 7, "pitch": 40, "start_time": 12.0, "duration": 4.0, "velocity": 100, "probability": 0.9},
            # Sustains all the way past void_end_beat (10.0..18.0) -> trimmed cleanly at 14.0 without re-triggering.
            {"pitch": 48, "start_time": 10.0, "duration": 8.0, "velocity": 90},
            # Starts exactly on void_start_beat (14.0) -> removed.
            {"pitch": 42, "start_time": 14.0, "duration": 0.25, "velocity": 85},
            # Inside void and spills across void_end_beat (15.5..16.5) -> removed because attack is inside void.
            {"pitch": 38, "start_time": 15.5, "duration": 1.0, "velocity": 110},
            # Vocal / pickup pitch inside void -> preserved untouched when pitch in keep_pitches.
            {"note_id": 99, "pitch": 72, "start_time": 15.0, "duration": 1.0, "velocity": 112, "mute": False},
            # Starts right on drop downbeat void_end_beat (16.0) -> untouched.
            {"pitch": 36, "start_time": 16.0, "duration": 0.5, "velocity": 127},
        ]
        snapshot = [dict(n) for n in original]

        result = apply_pre_drop_void(original, 14.0, 16.0, keep_pitches={72})
        # Input dicts must never be mutated in place.
        self.assertEqual(original, snapshot)

        self.assertEqual(result, [
            {"pitch": 36, "start_time": 12.0, "duration": 1.0, "velocity": 118},
            {"pitch": 36, "start_time": 13.0, "duration": 1.0, "velocity": 118},
            {"pitch": 40, "start_time": 12.0, "duration": 2.0, "velocity": 100, "probability": 0.9},
            {"pitch": 48, "start_time": 10.0, "duration": 4.0, "velocity": 90},
            {"pitch": 72, "start_time": 15.0, "duration": 1.0, "velocity": 112, "mute": False},
            {"pitch": 36, "start_time": 16.0, "duration": 0.5, "velocity": 127},
        ])

        # Every returned note is immediately valid for Operations.note_values / edit_notes.
        for note in result:
            Operations.note_values(note)
            if note["pitch"] != 72:
                end = note["start_time"] + note["duration"]
                self.assertTrue(end <= 14.0 or note["start_time"] >= 16.0)

    def test_empty_notes_and_tuple_inputs(self):
        self.assertEqual(apply_pre_drop_void([], 14.0, 16.0), [])
        notes = ({"pitch": 60, "start_time": 14.5, "duration": 0.5},)
        self.assertEqual(apply_pre_drop_void(notes, 14.0, 16.0, keep_pitches=[60]), [
            {"pitch": 60, "start_time": 14.5, "duration": 0.5},
        ])

    def test_rejects_invalid_void_and_note_inputs(self):
        valid_note = {"pitch": 60, "start_time": 0.0, "duration": 1.0}
        for bad_notes in (None, "notes", {"pitch": 60}, 42):
            with self.subTest(bad_notes=bad_notes), self.assertRaisesRegex(ValueError, "sequence"):
                apply_pre_drop_void(bad_notes, 14.0, 16.0)

        for v0, v1 in ((14.0, 14.0), (16.0, 14.0), (float("nan"), 16.0), (True, 16.0), (14.0, float("inf"))):
            with self.subTest(v0=v0, v1=v1), self.assertRaises(ValueError):
                apply_pre_drop_void([valid_note], v0, v1)

        for bad_keep in ("60", {60: True}, [128], [-1], [True], [60.0], 60):
            with self.subTest(bad_keep=bad_keep), self.assertRaises(ValueError):
                apply_pre_drop_void([valid_note], 14.0, 16.0, keep_pitches=bad_keep)

        bad_note_dicts = [
            "not-a-dict",
            {"pitch": 60, "start_time": 0.0},
            {"pitch": 60, "start_time": 0.0, "duration": 1.0, "bogus": 1},
            {"pitch": 128, "start_time": 0.0, "duration": 1.0},
            {"pitch": True, "start_time": 0.0, "duration": 1.0},
            {"pitch": 60, "start_time": 0.0, "duration": 0.0},
            {"pitch": 60, "start_time": 0.0, "duration": -0.5},
            {"pitch": 60, "start_time": 0.0, "duration": 1.0, "velocity": 0},
            {"pitch": 60, "start_time": 0.0, "duration": 1.0, "velocity": 128},
            {"pitch": 60, "start_time": 0.0, "duration": 1.0, "mute": 1},
            {"pitch": 60, "start_time": 0.0, "duration": 1.0, "probability": 1.5},
        ]
        for bad_note in bad_note_dicts:
            with self.subTest(bad_note=bad_note), self.assertRaises(ValueError):
                apply_pre_drop_void([bad_note], 14.0, 16.0)

    def test_limit_applies_to_output_not_input(self):
        before = {"pitch": 60, "start_time": 0, "duration": 1}
        inside = {**before, "start_time": 2}
        self.assertEqual(len(apply_pre_drop_void([before] * MIDI_NOTE_LIMIT + [inside], 2, 3)), MIDI_NOTE_LIMIT)
        with self.assertRaisesRegex(ValueError, str(MIDI_NOTE_LIMIT)):
            apply_pre_drop_void([before] * (MIDI_NOTE_LIMIT + 1), 2, 3)


class ReverbThrowTests(unittest.TestCase):
    def test_swell_peaks_on_barline_seam_and_returns_to_base_wet(self):
        param = NS(name="Send A", min=0.0, max=1.0)
        steps = build_reverb_throw_steps(15.0, 17.0, base_wet=0.25, peak_wet=0.68, steps=16)
        self.assertEqual(len(steps), 16)
        self.assertEqual(steps[0]["time"], 15.0)
        self.assertEqual(steps[0]["value"], 0.25)
        # Midpoint step index 8 begins right on the barline seam (16.0) at peak_wet.
        self.assertAlmostEqual(steps[8]["time"], 16.0, places=12)
        self.assertEqual(steps[8]["value"], 0.68)
        # Final step ends at throw_end (17.0) and resets cleanly to base_wet.
        self.assertAlmostEqual(steps[-1]["time"] + steps[-1]["duration"], 17.0, places=12)
        self.assertEqual(steps[-1]["value"], 0.25)

        for i in range(8):
            self.assertLess(steps[i]["value"], steps[i + 1]["value"])
        for i in range(8, 15):
            self.assertGreater(steps[i]["value"], steps[i + 1]["value"])
        for prev, curr in zip(steps, steps[1:]):
            self.assertAlmostEqual(prev["time"] + prev["duration"], curr["time"], places=12)
            self.assertTrue(0.25 <= curr["value"] <= 0.68)

        self.assertEqual(len(Operations.envelope_steps(steps, param)), 16)

    def test_minimum_steps_and_zero_to_full_wet_boundaries(self):
        minimal = build_reverb_throw_steps(14.0, 17.0, base_wet=0.0, peak_wet=1.0, steps=3)
        self.assertEqual(minimal, [
            {"time": 14.0, "duration": 1.0, "value": 0.0},
            {"time": 15.0, "duration": 1.0, "value": 1.0},
            {"time": 16.0, "duration": 1.0, "value": 0.0},
        ])
        equal_wet = build_reverb_throw_steps(14.0, 16.0, base_wet=0.3, peak_wet=0.3, steps=4)
        self.assertTrue(all(step["value"] == 0.3 for step in equal_wet))
        odd_steps = build_reverb_throw_steps(0, 5, steps=5)
        peak = max(odd_steps, key=lambda step: step["value"])
        self.assertLessEqual(peak["time"], 2.5)
        self.assertGreater(peak["time"] + peak["duration"], 2.5)

    def test_rejects_invalid_throw_parameters(self):
        cases = [
            ((16.0, 16.0), {}, "greater than throw_start"),
            ((17.0, 16.0), {}, "greater than throw_start"),
            ((15.0, 17.0), {"base_wet": -0.01}, "base_wet must be >= 0.0"),
            ((15.0, 17.0), {"peak_wet": 1.01}, "peak_wet must be <= 1.0"),
            ((15.0, 17.0), {"base_wet": 0.6, "peak_wet": 0.4}, "peak_wet must be greater than or equal"),
            ((15.0, 17.0), {"base_wet": True}, "finite"),
            ((15.0, 17.0), {"steps": 2}, "steps must be >= 3"),
            ((15.0, 17.0), {"steps": ENVELOPE_STEP_LIMIT + 1}, "steps must be <= 1024"),
            ((15.0, 17.0), {"steps": 16.0}, "integer"),
        ]
        for args, kwargs, pattern in cases:
            with self.subTest(args=args, kwargs=kwargs), self.assertRaisesRegex(ValueError, pattern):
                build_reverb_throw_steps(*args, **kwargs)


class SnareRollTests(unittest.TestCase):
    def test_accelerating_grid_roll_velocity_curve_and_operations_compatibility(self):
        roll = build_snare_roll(
            start_beat=8.0,
            end_beat=16.0,
            pitch=39,
            start_subdivision=0.5,
            end_subdivision=0.25,
            vel_start=80,
            vel_end=124,
        )
        # First 4 beats (8.0..12.0) at 0.5 -> 8 hits; next 4 beats (12.0..16.0) at 0.25 -> 16 hits.
        self.assertEqual(len(roll), 24)
        self.assertEqual(roll[0]["start_time"], 8.0)
        self.assertEqual(roll[0]["velocity"], 80)
        self.assertEqual(roll[-1]["start_time"], 15.75)
        self.assertEqual(roll[-1]["velocity"], 124)
        self.assertLessEqual(roll[-1]["start_time"] + roll[-1]["duration"], 16.0)

        iois = [b["start_time"] - a["start_time"] for a, b in zip(roll, roll[1:])]
        self.assertTrue(all(math.isclose(dt, 0.5) for dt in iois[:8]))
        self.assertTrue(all(math.isclose(dt, 0.25) for dt in iois[8:]))
        for prev_dt, curr_dt in zip(iois, iois[1:]):
            self.assertLessEqual(curr_dt, prev_dt + 1e-12)

        for prev, curr in zip(roll, roll[1:]):
            self.assertEqual(prev["pitch"], 39)
            self.assertLessEqual(prev["start_time"] + prev["duration"], curr["start_time"])
            self.assertLessEqual(prev["velocity"], curr["velocity"])

        for note in roll:
            Operations.note_values(note)

    def test_multi_stage_halving_steady_roll_and_single_hit_window(self):
        # 4-stage roll: 1.0 -> 0.5 -> 0.25 -> 0.125 across 16 beats (4 + 8 + 16 + 32 = 60 hits).
        four_stage = build_snare_roll(0.0, 16.0, pitch=38, start_subdivision=1.0, end_subdivision=0.125)
        self.assertEqual(len(four_stage), 60)
        self.assertEqual(four_stage[0]["start_time"], 0.0)
        self.assertEqual(four_stage[4]["start_time"], 4.0)
        self.assertEqual(four_stage[12]["start_time"], 8.0)
        self.assertEqual(four_stage[28]["start_time"], 12.0)
        self.assertEqual(four_stage[-1]["start_time"], 15.875)

        # Steady 16th-note roll with rising velocity.
        steady = build_snare_roll(14.0, 15.0, start_subdivision=0.25, end_subdivision=0.25, vel_start=90, vel_end=120)
        self.assertEqual([n["start_time"] for n in steady], [14.0, 14.25, 14.5, 14.75])
        self.assertEqual((steady[0]["velocity"], steady[-1]["velocity"]), (90, 120))

        # Non-power-of-two triplet acceleration and single-hit short window.
        triplet = build_snare_roll(0.0, 3.0, start_subdivision=0.75, end_subdivision=0.25, vel_start=70, vel_end=127)
        self.assertEqual((triplet[0]["velocity"], triplet[-1]["velocity"]), (70, 127))
        self.assertLessEqual(triplet[-1]["start_time"] + triplet[-1]["duration"], 3.0)

        single = build_snare_roll(0.0, 0.25, start_subdivision=0.5, end_subdivision=0.25, vel_start=95, vel_end=120)
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0]["start_time"], 0.0)
        self.assertEqual(single[0]["velocity"], 95)
        self.assertLessEqual(single[0]["duration"], 0.25)

    def test_fractional_grid_and_small_subdivisions_progress_without_snapping(self):
        for spacing in (0.1, 2.5e-13):
            with self.subTest(spacing=spacing):
                roll = build_snare_roll(0, 4 * spacing, start_subdivision=spacing, end_subdivision=spacing)
                self.assertEqual([note["start_time"] for note in roll], [i * spacing for i in range(4)])
                for note in roll:
                    Operations.note_values(note)
        decimal = build_snare_roll(0, 0.9, start_subdivision=0.3, end_subdivision=0.3)
        self.assertEqual([note["start_time"] for note in decimal], [0, 0.3, 0.6])
        # A real hit one float before the end survives when the grid is that fine.
        spacing = math.ulp(1.0)
        fine = build_snare_roll(1, 1 + 2 * spacing, start_subdivision=spacing, end_subdivision=spacing)
        self.assertEqual([note["start_time"] for note in fine], [1, 1 + spacing])
        with self.assertRaisesRegex(ValueError, "too small"):
            build_snare_roll(1, 2, start_subdivision=1e-20, end_subdivision=1e-20)

    def test_rejects_invalid_snare_roll_parameters(self):
        cases = [
            ((8.0, 8.0), {}, "greater than start_beat"),
            ((10.0, 8.0), {}, "greater than start_beat"),
            ((0.0, 4.0), {"pitch": -1}, "pitch must be >= 0"),
            ((0.0, 4.0), {"pitch": 128}, "pitch must be <= 127"),
            ((0.0, 4.0), {"pitch": 39.0}, "integer"),
            ((0.0, 4.0), {"pitch": True}, "integer"),
            ((0.0, 4.0), {"start_subdivision": 0.0}, "greater than zero"),
            ((0.0, 4.0), {"end_subdivision": -0.25}, "greater than zero"),
            ((0.0, 4.0), {"start_subdivision": 0.25, "end_subdivision": 0.5}, "accelerating"),
            ((0.0, 4.0), {"vel_start": 0}, "vel_start must be >= 1.0"),
            ((0.0, 4.0), {"vel_end": 128}, "vel_end must be <= 127.0"),
            ((0.0, 4.0), {"vel_start": 110, "vel_end": 90}, "vel_end must be >= vel_start"),
            ((0.0, 4.0), {"vel_start": False}, "finite"),
            ((0.0, 100.0), {"start_subdivision": 0.01, "end_subdivision": 0.01}, str(MIDI_NOTE_LIMIT)),
        ]
        for args, kwargs, pattern in cases:
            with self.subTest(args=args, kwargs=kwargs), self.assertRaisesRegex(ValueError, pattern):
                build_snare_roll(*args, **kwargs)


class BridgeTransitionTests(unittest.TestCase):
    def test_notes_and_envelopes_round_trip_through_dispatch(self):
        live = FakeLive()
        dispatch = Operations(live.live, live.get_song).dispatch
        target = {"track_index": 0, "clip_index": 0}

        roll = build_snare_roll(0, 3, pitch=38)
        pickup = {"pitch": 42, "start_time": 2.75, "duration": 0.25, "velocity": 91,
                  "probability": 0.75, "velocity_deviation": 2, "release_velocity": 48, "mute": False}
        sustained = {"pitch": 60, "start_time": 0, "duration": 3.5}
        drop = {"pitch": 36, "start_time": 3, "duration": 0.5}
        dispatch("edit_notes", {**target, "mode": "append", "notes": [*roll, pickup, sustained, drop]})
        original = dispatch("read_clip", target)["notes"]
        void = apply_pre_drop_void(original, 2.5, 3, keep_pitches=(42,))
        result = dispatch("edit_notes", {**target, "mode": "replace_all", "notes": void})
        self.assertEqual(result["added"], len(void))
        readback = dispatch("read_clip", target)["notes"]
        self.assertEqual([{k: v for k, v in note.items() if k != "note_id"} for note in readback], void)
        self.assertEqual([(n["pitch"], n["start_time"], n["duration"]) for n in readback if n["pitch"] != 38],
                         [(42, 2.75, 0.25), (60, 0, 2.5), (36, 3, 0.5)])

        envelope = {**target, "parameter": "send:0"}
        ramp = build_envelope_ramp(0, 2, 0, 0.25, steps=4, curve="exp_in")
        throw = build_reverb_throw_steps(2, 4, steps=4)
        self.assertEqual(dispatch("edit_envelopes", {**envelope, "mode": "replace", "steps": ramp + throw}),
                         {"exists": True, "steps": 8})
        # Ramps take raw units; the bridge rejects values outside the selected parameter's range.
        invalid = build_envelope_ramp(0, 2, 0, 2)
        with self.assertRaises(ValueError):
            dispatch("edit_envelopes", {**envelope, "mode": "replace", "steps": invalid})
        read = {**envelope, "mode": "read", "times": [0, 1.5, 2, 3, 3.75]}
        self.assertEqual([s["value"] for s in dispatch("edit_envelopes", read)["samples"]],
                         [0, 0.25, 0.25, 0.68, 0.25])
        self.assertEqual(dispatch("edit_envelopes", {**envelope, "mode": "replace", "steps": throw}),
                         {"exists": True, "steps": 4})


if __name__ == "__main__":
    unittest.main()
