import unittest
from unittest.mock import Mock

from lib.music import MIDI_ANALYSIS_MAX_NOTES, analyze_midi_clip


def note(pitch=60, time=0, duration=0.25, **metadata):
    return {"pitch": pitch, "start_time": time, "duration": duration, **metadata}


class InlineMidiAnalysisTests(unittest.TestCase):
    def test_scale_fit_velocity_timing_and_muted_notes(self):
        notes = [note(61, 2, velocity=110), note(60, 0, velocity=90),
                 note(63, 1.5, velocity=100, note_id=3, probability=0.5),
                 note(66, 1, mute=True, velocity=1)]
        result = analyze_midi_clip(notes=notes, length_beats=4, root="c", scale="Natural Minor")
        self.assertEqual((result["source"], result["role"], result["role_requested"]), ("inline", "melody", "auto"))
        self.assertEqual((result["note_count"], result["active_note_count"], result["muted_note_count"]), (4, 3, 1))
        self.assertEqual((result["root"], result["scale"], result["in_scale_ratio"]), ("C", "natural_minor", 0.6667))
        self.assertEqual(result["out_of_scale_notes"], [{"pitch": 61, "time": 2.0}])
        self.assertEqual(result["pitch_range"], {"min_midi": 60, "max_midi": 63, "span_semitones": 3, "unique_pitches": 3})
        self.assertEqual((result["velocity_min"], result["velocity_max"], result["velocity_std"]), (90, 110, 8.165))
        self.assertEqual((result["onbeat_ratio"], result["offbeat_ratio"]), (0.6667, 0.3333))
        self.assertEqual((result["occupied_beat_ratio"], result["rest_ratio"]), (0.1875, 0.8125))
        self.assertIn("outside C natural_minor", result["summary"])

    def test_dense_overlapping_chord_but_not_open_voiced_seventh(self):
        notes = [note(pitch, 0, 1, velocity=82 + i) for i, pitch in enumerate((48, 55, 59, 64))]
        notes += [note(pitch, 1, velocity=90 + i) for i, pitch in enumerate((60, 61, 64))]
        notes.append(note(67, 1.125))
        result = analyze_midi_clip(notes=notes, length_beats=4)
        self.assertEqual((result["role"], result["max_polyphony"], result["dense_cluster_beats"]), ("chords", 4, [1.125]))
        self.assertIn("Dense or altered", result["summary"])
        clean = analyze_midi_clip(notes=notes[:4], length_beats=4)
        self.assertEqual(clean["warnings"], [])
        self.assertIn("no musical warnings", clean["summary"])

    def test_occupancy_merges_overlap_and_clips_pickup_and_tail(self):
        result = analyze_midi_clip(notes=[note(60, -1, 2), note(60, 0, 2), note(60, 3, 3)], length_beats=4)
        self.assertEqual((result["max_polyphony"], result["occupied_beat_ratio"], result["rest_ratio"]), (2, 0.75, 0.25))
        self.assertEqual(result["dense_cluster_beats"], [])

    def test_offbeat_bass_motion_and_velocity(self):
        notes = [note(36 + 12 * (i % 2), i + 0.5) for i in range(8)]
        result = analyze_midi_clip(notes=notes, length_beats=8)
        self.assertEqual((result["role"], result["repetitive_offbeat_run"], result["bass_unique_pitch_classes"]), ("bass", 8, 1))
        self.assertTrue(result["monotonous_bass"])
        for text in ("Repetitive offbeat", "Monotonous bassline", "Flat velocity"):
            self.assertIn(text, result["summary"])
        varied = analyze_midi_clip(notes=notes + [note(43, 4, velocity=108)], length_beats=8)
        self.assertEqual((varied["repetitive_offbeat_run"], varied["bass_unique_pitch_classes"]), (4, 2))
        self.assertFalse(varied["monotonous_bass"])
        self.assertFalse(any("Flat velocity" in warning for warning in varied["warnings"]))

    def test_drum_role_anchors_and_no_harmonic_diagnostics(self):
        notes = [note(36, 0), note(36, 0.5), note(35, 4.5),
                 note(38, 1), note(42, 1), note(44, 1), note(46, 1)]
        result = analyze_midi_clip(notes=notes, length_beats=8, root="Bb", scale="Major")
        self.assertEqual((result["role"], result["max_polyphony"], result["offbeat_kick_count"]), ("drums", 4, 2))
        self.assertIsNone(result["in_scale_ratio"])
        self.assertEqual(result["out_of_scale_notes"], [])
        self.assertEqual(result["dense_cluster_beats"], [])
        self.assertIn("1 without a bar downbeat anchor", result["summary"])
        anchored = analyze_midi_clip(notes=notes + [note(36, 4)], length_beats=8, role="drums")
        self.assertFalse(any("pocket" in warning for warning in anchored["warnings"]))

    def test_crowding_warns_for_continuous_phrasing_not_for_a_single_chord(self):
        notes = [note(60 + i, i, 1, velocity=90 + i) for i in range(4)]
        result = analyze_midi_clip(notes=notes, length_beats=4)
        self.assertEqual((result["max_polyphony"], result["rest_ratio"]), (1, 0.0))
        self.assertIn("Crowded phrasing", result["summary"])
        chord = analyze_midi_clip(notes=[note(p, 0, 4, velocity=p) for p in (48, 55, 60, 64)], length_beats=4)
        self.assertEqual(chord["rest_ratio"], 0)
        self.assertEqual(chord["warnings"], [])

    def test_empty_and_muted_only(self):
        for notes in ([], [note(mute=True)]):
            with self.subTest(notes=notes):
                result = analyze_midi_clip(notes=notes, length_beats=4)
                self.assertEqual((result["role"], result["active_note_count"], result["muted_note_count"]),
                                 ("unknown", 0, len(notes)))
                self.assertEqual((result["rest_ratio"], result["max_polyphony"], result["repetitive_offbeat_run"]), (1, 0, 0))
                self.assertIsNone(result["pitch_range"]["min_midi"])
                self.assertIsNone(result["velocity_std"])
                self.assertIn("no active", result["summary"])

    def test_sparse_long_clip_with_maximum_note_count(self):
        notes = [note(time=i + 0.5, duration=1) for i in range(MIDI_ANALYSIS_MAX_NOTES)]
        result = analyze_midi_clip(notes=notes, length_beats=10**12)
        self.assertEqual(result["repetitive_offbeat_run"], MIDI_ANALYSIS_MAX_NOTES)
        self.assertEqual(result["max_polyphony"], 1)

    def test_invalid_inputs(self):
        inline = {"notes": [], "length_beats": 4}
        for args, message in (
            ({}, "Provide either"), ({"notes": []}, "Both notes and length_beats"),
            ({"length_beats": 4}, "Both notes and length_beats"),
            (inline | {"track_index": 0, "clip_index": 0}, "Cannot mix"),
            (inline | {"arrangement": True}, "Cannot mix"),
            (inline | {"set_generation": "token"}, "Cannot mix"),
            ({"arrangement": True}, "Both track_index and clip_index"),
            ({"track_index": 0}, "Both track_index and clip_index"),
            ({"track_index": -1, "clip_index": 0}, "track_index must be"),
            ({"track_index": 0, "clip_index": True}, "clip_index must be"),
            (inline | {"arrangement": 1}, "arrangement must be a boolean"),
            (inline | {"set_generation": ""}, "set_generation must be"),
            (inline | {"role": "lead"}, "role must be one of"),
            (inline | {"root": "C"}, "both root and scale"),
            (inline | {"scale": "dorian"}, "both root and scale"),
            (inline | {"root": "H", "scale": "major"}, "Unsupported scale root"),
            (inline | {"root": "C", "scale": "fake"}, "Unsupported scale"),
            (inline | {"length_beats": 0}, "length_beats must be greater than zero"),
            (inline | {"length_beats": float("inf")}, "length_beats must be a finite number"),
            (inline | {"notes": {}}, "notes must be a list"),
            (inline | {"notes": [None]}, "must be an object"),
            (inline | {"notes": [{"pitch": 60}]}, "missing required field 'start_time'"),
            (inline | {"notes": [note(128)]}, "pitch must be an integer between"),
            (inline | {"notes": [note(True)]}, "pitch must be an integer between"),
            (inline | {"notes": [note(time=float('nan'))]}, "start_time must be a finite number"),
            (inline | {"notes": [note(time=10**400)]}, "start_time must be a finite number"),
            (inline | {"notes": [note(duration=-0.25)]}, "duration must be greater than zero"),
            (inline | {"notes": [note(time=1e308, duration=1e308)]}, "must have a finite end time"),
            (inline | {"notes": [note(velocity=128)]}, "velocity must be <= 127"),
            (inline | {"notes": [note(mute=0)]}, "mute must be a boolean"),
            (inline | {"notes": [note()] * (MIDI_ANALYSIS_MAX_NOTES + 1)}, "notes cannot exceed"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    analyze_midi_clip(**args)


class LiveMidiAnalysisTests(unittest.TestCase):
    def test_arrangement_guard_and_clip_meter(self):
        clip = Mock(return_value={"is_midi_clip": True, "name": "Kick pattern", "length": 7,
                                  "signature_numerator": 7, "signature_denominator": 8,
                                  "looping": False, "start_marker": 4,
                                  "notes": [note(36, 4), note(36, 7.5), note(36, 8, velocity=90), note(36, 8.5)]})
        song = Mock(return_value={"scale_mode": True, "root_note": 11, "scale_name": "Dorian"})
        target = {"track_index": 2, "clip_index": 1, "arrangement": True, "set_generation": "token"}
        result = analyze_midi_clip(**target, read_clip_fn=clip, read_set_fn=song)
        clip.assert_called_once_with(**target, include_notes=True)
        song.assert_called_once_with(set_generation="token")
        self.assertEqual((result["source"], result["arrangement"], result["clip_name"], result["role"]),
                         ("live", True, "Kick pattern", "drums"))
        self.assertEqual((result["root"], result["scale"], result["offbeat_kick_count"]), ("B", "dorian", 1))
        self.assertEqual((result["occupied_beat_ratio"], result["warnings"]), (0.1429, []))

    def test_explicit_scale_skips_set_read_and_longer_loop_is_relative(self):
        clip = Mock(return_value={"is_midi_clip": True, "name": "Stop Here", "length": 4,
                                  "looping": True, "loop_start": 8, "start_marker": 0,
                                  "notes": [note(61, 8), note(63, 9.5)]})
        song = Mock()
        result = analyze_midi_clip(track_index=0, clip_index=0, root="Db", scale="Minor Pentatonic",
                                  read_clip_fn=clip, read_set_fn=song)
        song.assert_not_called()
        self.assertEqual((result["role"], result["root"], result["in_scale_ratio"]), ("melody", "Db", 0.5))
        self.assertEqual(result["out_of_scale_notes"], [{"pitch": 63, "time": 1.5}])
        self.assertEqual(result["occupied_beat_ratio"], 0.125)

    def test_unavailable_or_disabled_set_scale_keeps_other_diagnostics(self):
        clip = Mock(return_value={"is_midi_clip": True, "length": 4, "notes": [note()]})
        for song in (Mock(side_effect=RuntimeError("metadata unavailable")),
                     Mock(return_value={"scale_mode": False, "root_note": 0, "scale_name": "Major"}),
                     Mock(return_value={"scale_mode": True, "root_note": 0, "scale_name": "Unsupported"})):
            with self.subTest(song=song):
                result = analyze_midi_clip(track_index=0, clip_index=0, read_clip_fn=clip, read_set_fn=song)
                self.assertIsNone(result["in_scale_ratio"])
                self.assertIsNone(result["root"])
                self.assertEqual(result["max_polyphony"], 1)

    def test_live_clip_errors_are_not_treated_as_empty_clips(self):
        song = Mock()
        for clip, error, message in (
            (Mock(side_effect=RuntimeError("Set has changed")), RuntimeError, "Set has changed"),
            (Mock(return_value={"is_midi_clip": False}), ValueError, "not a MIDI clip"),
            (Mock(return_value={"is_midi_clip": True, "length": 4}), ValueError, "notes must be a list"),
            (Mock(return_value={"is_midi_clip": True, "length": 0}), ValueError, "clip.length must be greater than zero"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(error, message):
                    analyze_midi_clip(track_index=0, clip_index=0, read_clip_fn=clip, read_set_fn=song)
        song.assert_not_called()
