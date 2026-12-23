"""Exercise scene and locator operations through dispatch against a fake Live Set."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from test_ableton_mcp import REMOTE_SCRIPT, FakeClip, FakeClipSlot, FakeLive, FakeTrack, Operations, note


class SceneTests(unittest.TestCase):
    def setUp(self):
        self.live = FakeLive()
        self.song = self.live.song
        self.call = Operations(self.live.live, self.live.get_song).dispatch

    def test_arrange_scene_copies_midi_and_audio_and_skips_empty_and_group(self):
        audio = FakeClip(8)
        audio.name, audio.is_audio_clip, audio.is_midi_clip = "Field", True, False
        audio_track = FakeTrack("Audio", midi=False, slots=[FakeClipSlot(audio), FakeClipSlot()])
        empty_track = FakeTrack("Empty", slots=[FakeClipSlot(), FakeClipSlot()])
        group_slot = FakeClipSlot()
        group_slot.is_group_slot = True
        self.song.tracks.extend([audio_track, empty_track, FakeTrack("Group", slots=[group_slot, FakeClipSlot()])])
        duplicate = audio_track.duplicate_clip_to_arrangement

        def duplicate_without_return(*args):
            duplicate(*args)

        generation = self.call("read_set", {})["set_generation"]
        with patch.object(audio_track, "duplicate_clip_to_arrangement", side_effect=duplicate_without_return):
            result = self.call("arrange_scene", {"scene_index": 0, "time": 16, "set_generation": generation})
        self.assertEqual(result, {"scene_index": 0, "time": 16., "arranged": [
            {"track_index": 0, "clip_name": "Verse", "start_time": 16., "end_time": 20.},
            {"track_index": 1, "clip_name": "Field", "start_time": 16., "end_time": 24.},
        ], "skipped_tracks": [2, 3], "set_generation": generation})
        self.assertIs(self.live.slot.clip, self.live.clip)
        self.assertIs(audio_track.clip_slots[0].clip, audio)
        self.assertEqual(self.live.undo, ["begin", "end"])

    def test_arrange_scene_filter_and_validation(self):
        other = FakeTrack("Other", slots=[FakeClipSlot(FakeClip()), FakeClipSlot()])
        self.song.tracks.append(other)
        for params in ({"track_indices": [0, 2]}, {"track_indices": [False]}, {"time": -1}, {"scene_index": 2}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("arrange_scene", {"scene_index": 0, "time": 0, **params})
        other.is_frozen = True
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.call("arrange_scene", {"scene_index": 0, "time": 0})
        self.assertEqual(self.live.track.arrangement_clips, [])
        self.assertEqual(self.live.undo, [])

        other.is_frozen = False
        result = self.call("arrange_scene", {"scene_index": 0, "time": 4, "track_indices": [1, 1]})
        self.assertEqual([clip["track_index"] for clip in result["arranged"]], [1])
        self.assertEqual(result["skipped_tracks"], [])
        self.assertEqual(self.live.track.arrangement_clips, [])
        self.assertEqual(len(other.arrangement_clips), 1)
        self.live.undo.clear()
        result = self.call("arrange_scene", {"scene_index": 1, "time": 4})
        self.assertEqual((result["arranged"], result["skipped_tracks"], self.live.undo), ([], [0, 1], []))

    def test_build_scene_appends_with_notes_and_envelopes_on_multiple_tracks(self):
        second = FakeTrack("Pad", slots=[FakeClipSlot(), FakeClipSlot()])
        self.song.tracks.append(second)
        generation = self.call("read_set", {})["set_generation"]
        step = {"time": 0, "duration": 2, "value": .5}
        result = self.call("build_scene", {"name": "Chorus", "color_index": 12, "tempo": 135,
                                           "set_generation": generation, "tracks": [
            {"track_index": 0, "length": 4, "name": "Kick", "color_index": 7, "notes": [note(36), note(38, 1)],
             "envelopes": [{"device_path": [0, 0, 0], "parameter": "Color", "steps": [step]}]},
            {"track_index": 1, "length": 8, "envelopes": [{"parameter": "pan", "steps": [step]}]},
        ]})
        self.assertEqual(result, {"scene_index": 2, "name": "Chorus", "clip_count": 2, "envelope_count": 2,
                                  "set_generation": self.call("read_set", {})["set_generation"]})
        self.assertNotEqual(result["set_generation"], generation)
        scene = self.song.scenes[2]
        self.assertEqual((scene.color_index, scene.tempo, scene.tempo_enabled), (12, 135., True))
        clip = self.live.track.clip_slots[2].clip
        self.assertEqual((clip.name, clip.length, clip.color_index), ("Kick", 4., 7))
        self.assertEqual([(n.pitch, n.start_time) for n in clip.notes], [(36, 0.), (38, 1.)])
        self.assertEqual(clip.automation_envelope(self.live.instrument.parameters[1]).value_at_time(1), .5)
        clip = second.clip_slots[2].clip
        self.assertEqual(clip.length, 8.)
        self.assertEqual(clip.automation_envelope(second.mixer_device.panning).value_at_time(1), .5)
        self.assertEqual(self.live.undo, ["begin", "end"])
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("arrange_scene", {"scene_index": 2, "time": 0, "set_generation": generation})

    def test_populate_existing_scene_without_overwriting_other_tracks(self):
        second = FakeTrack("Pad", slots=[FakeClipSlot(), FakeClipSlot()])
        self.song.tracks.append(second)
        scene = self.song.scenes[0]
        scene.tempo, scene.tempo_enabled = 130., True
        generation = self.call("read_set", {})["set_generation"]
        result = self.call("build_scene", {"scene_index": 0, "name": "Intro", "color_index": 2, "tempo": None,
                                           "tracks": [{"track_index": 1, "length": 4}]})
        self.assertEqual(result, {"scene_index": 0, "name": "Intro", "clip_count": 1, "envelope_count": 0,
                                  "set_generation": generation})
        self.assertEqual((scene.color_index, scene.tempo_enabled), (2, False))
        self.assertIs(self.live.slot.clip, self.live.clip)
        self.assertTrue(second.clip_slots[0].has_clip)
        self.assertEqual(self.live.undo, ["begin", "end"])

    def test_build_invalid_later_track_never_leaves_a_partial_scene(self):
        second = FakeTrack("Pad", slots=[FakeClipSlot(FakeClip()), FakeClipSlot()])
        self.song.tracks.append(second)
        self.song.tracks.append(FakeTrack("Audio", midi=False, slots=[FakeClipSlot(), FakeClipSlot()]))
        good = {"track_index": 0, "length": 4}
        for scene, tracks, error in (
            (-1, [good, {"track_index": 1, "length": 4, "notes": [note(128)]}], "pitch"),
            (-1, [good, {"track_index": 1, "length": 4, "envelopes": [{"parameter": "pan", "steps": [
                {"time": 0, "duration": 2, "value": 3},
            ]}]}], "Pan"),
            (-1, [good, {"track_index": 2, "length": 4}], "MIDI"),
            (-1, [good, good], "Duplicate track_index"),
            (0, [{"track_index": 1, "length": 4}], "already has a clip"),
        ):
            params = {"scene_index": scene, "name": "Do not write", "tracks": tracks}
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, error):
                self.call("build_scene", params)
        self.assertEqual([scene.name for scene in self.song.scenes], ["Scene A", "Scene B"])
        self.assertEqual(self.live.undo, [])

    def test_native_build_failure_closes_undo_and_invalidates_old_generation(self):
        before = self.call("read_set", {})["set_generation"]
        params = {"set_generation": before, "tracks": [{"track_index": 0, "length": 4}]}
        with patch.object(FakeClipSlot, "create_clip", side_effect=RuntimeError("Native clip failed")):
            with self.assertRaisesRegex(RuntimeError, "Native clip failed"):
                self.call("build_scene", params)
        self.assertFalse(self.live.track.clip_slots[2].has_clip)
        self.assertEqual(self.live.undo, ["begin", "end"])
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("build_scene", params)
        result = self.call("build_scene", {**params, "scene_index": 2,
                                           "set_generation": self.call("read_set", {})["set_generation"]})
        self.assertEqual(result["clip_count"], 1)
        self.assertEqual(len(self.song.scenes), 3)

    def test_batch_reuses_undo_group_after_native_arrangement_failure(self):
        other = FakeTrack("Native", slots=[FakeClipSlot(FakeClip()), FakeClipSlot()])
        self.song.tracks.append(other)
        other.duplicate_clip_to_arrangement = Mock(side_effect=RuntimeError("Native copy failed"))
        steps = [
            {"method": "arrange_scene", "params": {"scene_index": 0, "time": 4}},
            {"method": "build_scene", "params": {"scene_index": 1, "tracks": [{"track_index": 0, "length": 4}]}},
        ]
        result = self.call("batch", {"ops": steps})["results"]
        self.assertEqual(result[0], {"method": "arrange_scene", "error": "Native copy failed"})
        self.assertEqual(result[1]["result"]["clip_count"], 1)
        self.assertEqual(len(self.live.track.arrangement_clips), 1)
        self.assertEqual(self.live.undo, ["begin", "end"])
        # A failure outside a batch must also close its undo group and allow a retry.
        with self.assertRaisesRegex(RuntimeError, "Native copy failed"):
            self.call("arrange_scene", {"scene_index": 0, "time": 8, "track_indices": [1]})
        self.call("arrange_scene", {"scene_index": 0, "time": 8, "track_indices": [0]})
        self.assertEqual(self.live.undo, ["begin", "end"] * 3)


class CueTests(unittest.TestCase):
    def setUp(self):
        self.live = FakeLive()
        self.song = self.live.song
        self.song.current_song_time = 2.
        self.song.cue_points = [NS(name="Intro", time=8.), NS(name="Outro", time=32.)]
        self.song.is_cue_point_selected = lambda: any(c.time == self.song.current_song_time
                                                      for c in self.song.cue_points)
        self.song.set_or_delete_cue = Mock(side_effect=self.toggle)
        self.dispatch = Operations(self.live.live, self.live.get_song).dispatch

    def toggle(self):
        cues = self.song.cue_points
        time = self.song.current_song_time
        if self.song.is_cue_point_selected():
            cues[:] = [cue for cue in cues if cue.time != time]
        else:
            cues.append(NS(name="Locator", time=time))
            cues.sort(key=lambda cue: cue.time)

    def call(self, action, **params):
        return self.dispatch("cue_points", {"action": action, **params})

    def test_read_jump_and_rename(self):
        generation = self.dispatch("read_set", {})["set_generation"]
        self.assertEqual(self.call("read"), {"cue_points": [
            {"index": 0, "name": "Intro", "time": 8.}, {"index": 1, "name": "Outro", "time": 32.},
        ], "set_generation": generation})
        native_jump = Mock()
        self.song.cue_points[0].jump = native_jump
        self.assertEqual(self.call("jump", name="Intro")["index"], 0)
        native_jump.assert_called_once_with()
        self.assertEqual(self.call("jump", cue_index=1)["time"], 32.)
        self.assertEqual(self.song.current_song_time, 32.)
        self.assertEqual(self.call("rename", name="Outro", new_name="Finale"),
                         {"index": 1, "name": "Finale", "time": 32., "set_generation": generation})
        self.assertEqual(self.call("read")["cue_points"][1]["name"], "Finale")

    def test_create_and_delete_preserve_playhead_and_invalidate_cue_indices(self):
        original = self.call("read")["set_generation"]
        created = self.call("create", time=16.5, name="Break", set_generation=original)
        self.assertEqual((created["index"], created["name"], created["time"]), (1, "Break", 16.5))
        self.assertNotEqual(created["set_generation"], original)
        self.assertEqual(self.song.current_song_time, 2.)
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("delete", cue_index=1, set_generation=original)
        deleted = self.call("delete", name="Break", set_generation=created["set_generation"])
        self.assertTrue(deleted["deleted"])
        self.assertNotEqual(deleted["set_generation"], created["set_generation"])
        self.assertEqual(self.song.current_song_time, 2.)
        self.assertEqual([cue.name for cue in self.song.cue_points], ["Intro", "Outro"])
        self.assertEqual(self.live.undo, ["begin", "end"] * 2)
        self.assertEqual(self.call("create")["time"], 2.)

    def test_invalid_missing_ambiguous_and_unsupported_operations(self):
        for action, params, error in (
            ("read", {"time": 4}, "Incompatible"), ("jump", {"cue_index": 2}, "not found"),
            ("delete", {"name": "Missing"}, "not found"), ("rename", {"name": "Intro"}, "new_name"),
            ("jump", {"name": "Intro", "cue_index": 0}, "exactly one"),
            ("create", {"time": 8}, "already exists"),
        ):
            with self.subTest(action=action, params=params), self.assertRaisesRegex(ValueError, error):
                self.call(action, **params)
        self.song.cue_points[1].name = "Intro"
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.call("delete", name="Intro")
        self.song.is_playing = True
        with self.assertRaisesRegex(ValueError, "Stop Live playback"):
            self.call("delete", cue_index=0)
        self.song.set_or_delete_cue.assert_not_called()
        self.song.is_playing = False
        del self.song.set_or_delete_cue
        with self.assertRaisesRegex(ValueError, "set_or_delete_cue"):
            self.call("create", time=16)
        self.song.cue_points[0] = NS(time=8., jump=Mock(side_effect=NotImplementedError))
        with self.assertRaisesRegex(ValueError, "jumping"):
            self.call("jump", cue_index=0)

        class ReadOnlyCue:
            __slots__ = ()
            name, time = "Fixed", 8.

        self.song.cue_points[0] = ReadOnlyCue()
        with self.assertRaisesRegex(ValueError, "renaming"):
            self.call("rename", cue_index=0, new_name="Other")
        del self.song.cue_points
        with self.assertRaisesRegex(ValueError, "does not expose"):
            self.call("read")

    def test_toggle_failure_closes_undo_and_restores_playhead(self):
        generation = self.call("read")["set_generation"]
        self.song.is_cue_point_selected = lambda: False
        with self.assertRaisesRegex(ValueError, "expected cue position"):
            self.call("delete", cue_index=0)
        self.song.set_or_delete_cue.assert_not_called()
        with patch.object(self.song, "set_or_delete_cue", return_value=None):
            with self.assertRaisesRegex(ValueError, "expected cue change"):
                self.call("create", time=16)
        self.assertEqual(self.song.current_song_time, 2.)
        self.assertEqual(self.live.undo, ["begin", "end"] * 2)
        self.assertEqual(self.call("read")["set_generation"], generation)
        self.assertEqual(self.call("create", time=16)["time"], 16.)


class SyntaxTests(unittest.TestCase):
    def test_python_311_grammar(self):
        for path in (REMOTE_SCRIPT / "Ableton_MCP" / "operations.py", Path(__file__)):
            ast.parse(path.read_text(), filename=str(path), feature_version=(3, 11))
