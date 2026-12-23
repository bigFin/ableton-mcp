"""Exercise the workflow shortcuts through the Live operations dispatcher."""

import ast
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from test_ableton_mcp import REMOTE_SCRIPT, FakeLive, FakeTrack, Operations


def parameter(name, value, original_name=None):
    return NS(name=name, value=value, original_name=original_name or name,
              str_for_value=lambda raw: f"{raw:.1f} units")


class Untouched:
    def __iter__(self):
        raise AssertionError("This operation must not traverse this collection")


class WorkflowQoLTests(unittest.TestCase):
    def setUp(self):
        self.live = FakeLive()
        self.song = self.live.song
        self.ops = Operations(self.live.live, self.live.get_song)
        self.generation = self.call("read_set")["set_generation"]

    def call(self, method, **params):
        return self.ops.dispatch(method, params)

    def test_find_tracks_filters_without_reading_clips_or_unmatched_devices(self):
        midi = self.live.track
        midi.name, midi.color_index, midi.mute, midi.solo, midi.arm = "Straße Lead", 12, True, True, True
        audio = FakeTrack("Street Bass", midi=False)
        audio.color_index, audio.can_be_armed = 14, True
        group = FakeTrack("Street Group", midi=False)
        group.color_index, group.is_foldable = 16, True
        del group.arm  # Live does not expose this switch on groups.
        self.song.tracks.extend([audio, group])
        for track in self.song.tracks:
            track.clip_slots = Untouched()
        audio.devices = group.devices = Untouched()
        midi.devices[0].chains = Untouched()
        result = self.call("find_tracks", query="STRASSE", kind="midi", muted=True, soloed=True, armed=True)
        self.assertEqual(result, {"tracks": [{"index": 0, "name": "Straße Lead", "kind": "midi", "color_index": 12,
                                            "mute": True, "solo": True, "arm": True, "device_count": 1,
                                            "device_names": ["Rack"]}],
                                  "total_tracks": 3, "set_generation": self.generation})
        audio.devices = group.devices = []
        self.assertEqual([t["index"] for t in self.call("find_tracks")["tracks"]], [0, 1, 2])
        self.assertEqual([t["index"] for t in self.call("find_tracks", kind="audio")["tracks"]], [1])
        self.assertEqual([t["arm"] for t in self.call("find_tracks", kind="group")["tracks"]], [None])
        result = self.call("find_tracks", muted=False, soloed=False, armed=False)
        self.assertEqual([t["index"] for t in result["tracks"]], [1, 2])
        self.assertEqual(self.call("find_tracks", query="missing")["tracks"], [])
        for params in ({"query": False}, {"kind": "return"}, {"muted": 1}, {"soloed": "true"}, {"armed": 0}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("find_tracks", **params)

    def test_track_chain_reports_top_level_devices_and_original_parameter_indices(self):
        names = ["Dry/Wet", "Filter Frequency", "Bass Mono", "Bass Freq", "Width", "Resonance", "Threshold",
                 "Ratio", "Mix", "Output", "Decay", "Feedback", "Amount", "Drive", "Bits", "Downsample"]
        params = [parameter("Device On", 1), parameter("Mode", 0), parameter("Level", 2, "Gain")]
        params.extend(parameter(name, i) for i, name in enumerate(names, 3))
        rack = NS(name="Tone", class_name="Rack", is_active=True, parameters=params, chains=Untouched())
        fallback = NS(name="Synth", class_name="Instrument", is_active=False, parameters=[
            parameter("Power", 1, "Device On"), NS(name="Mode", value=0),
            *(parameter(f"Control {i}", i) for i in range(1, 6)),
        ])
        self.live.track.devices = [rack, fallback]
        result = self.call("track_chain_summary", track_index=0)
        self.assertEqual(result, {"track_index": 0, "track_type": "track", "track_name": "MIDI", "devices": [
            {"index": 0, "name": "Tone", "class_name": "Rack", "enabled": True, "key_params": [
                {"index": i, "name": name, "value": i, "display": f"{i:.1f} units"}
                for i, name in enumerate(["Level", *names[:7]], 2)
            ]},
            {"index": 1, "name": "Synth", "class_name": "Instrument", "enabled": False, "key_params": [
                {"index": 1, "name": "Mode", "value": 0, "display": "0"},
                *({"index": i + 1, "name": f"Control {i}", "value": i, "display": f"{i:.1f} units"}
                  for i in range(1, 4)),
            ]},
        ], "set_generation": self.generation})
        self.live.return_track.devices = [NS(name="Switch", class_name="Switch", is_active=True,
                                             parameters=[parameter("Device On", 1)])]
        self.assertEqual(self.call("track_chain_summary", track_index=0, track_type="return")["devices"], [
            {"index": 0, "name": "Switch", "class_name": "Switch", "enabled": True, "key_params": []},
        ])
        self.assertEqual(self.call("track_chain_summary", track_index=0, track_type="master"),
                         {"track_index": 0, "track_type": "master", "track_name": "Master", "devices": [],
                          "set_generation": self.generation})
        for index, kind in ((1, "track"), (1, "return"), (1, "master"), (0, "group"), (False, "track")):
            with self.subTest(index=index, kind=kind), self.assertRaises(ValueError):
                self.call("track_chain_summary", track_index=index, track_type=kind)

    def test_mixer_named_snapshots_restore_switches_only_in_one_undo_step(self):
        midi, ret = self.live.track, self.live.return_track
        audio = FakeTrack("Bass", midi=False)
        audio.can_be_armed, audio.solo, audio.arm = True, True, True
        group = FakeTrack("Group", midi=False)
        group.is_foldable, group.mute = True, True
        del group.arm
        self.song.tracks.extend([audio, group])
        midi.solo, midi.arm = True, True
        for action, name, count, names in (("list", "default", 0, []), ("save", "default", 3, ["default"])):
            self.assertEqual(self.call("snapshot_mixer", action=action),
                             {"action": action, "name": name, "track_count": count, "snapshots": names,
                              "set_generation": self.generation})
        midi.mute, midi.solo, midi.arm = True, False, False
        audio.solo, audio.arm, group.mute = False, False, False
        ret.solo = True
        midi.mixer_device.volume.value = .35
        self.assertEqual(self.call("snapshot_mixer", action="save", name="alternate")["snapshots"],
                         ["alternate", "default"])
        self.assertEqual(self.live.undo, [])
        self.assertEqual(self.call("snapshot_mixer", action="restore"),
                         {"action": "restore", "name": "default", "track_count": 3,
                          "snapshots": ["alternate", "default"], "set_generation": self.generation})
        self.assertEqual((midi.mute, midi.solo, midi.arm, audio.solo, audio.arm, group.mute),
                         (False, True, True, True, True, True))
        self.assertEqual((ret.solo, midi.mixer_device.volume.value, hasattr(group, "arm")), (True, .35, False))
        self.assertEqual(self.live.undo, ["begin", "end"])
        self.call("snapshot_mixer", action="restore", name="alternate")
        self.assertEqual((midi.mute, midi.solo, midi.arm, audio.solo, audio.arm, group.mute),
                         (True, False, False, False, False, False))
        self.assertEqual(self.call("snapshot_mixer", action="delete", name="alternate"),
                         {"action": "delete", "name": "alternate", "track_count": 3, "snapshots": ["default"],
                          "set_generation": self.generation})
        for params in ({"action": "restore", "name": "alternate"}, {"action": "delete", "name": "missing"},
                       {"action": "overwrite"}, {"action": "save", "name": ""}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("snapshot_mixer", **params)
        self.assertEqual(self.live.undo, ["begin", "end"] * 2)

    def test_mixer_rejects_changed_tracks_before_writing_and_is_scoped_to_set(self):
        midi = self.live.track
        bass = FakeTrack("Bass")
        self.song.tracks.append(bass)
        self.call("snapshot_mixer", action="save")
        midi.mute = True
        self.song.tracks.reverse()
        with self.assertRaisesRegex(ValueError, "Track layout changed"):
            self.call("snapshot_mixer", action="restore")
        self.song.tracks.reverse()
        bass.can_be_armed = False
        with self.assertRaisesRegex(ValueError, "Arm availability changed"):
            self.call("snapshot_mixer", action="restore")
        self.assertTrue(midi.mute)
        self.assertEqual(self.live.undo, [])

        bass.can_be_armed = True
        new_generation = self.call("edit_scene", action="create")["set_generation"]
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("snapshot_mixer", action="restore", set_generation=self.generation)
        self.call("snapshot_mixer", action="restore", set_generation=new_generation)
        self.assertFalse(midi.mute)
        self.live.song = FakeLive().song
        result = self.call("snapshot_mixer", action="list")
        self.assertEqual(result["snapshots"], [])
        self.assertNotEqual(result["set_generation"], new_generation)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.call("snapshot_mixer", action="restore")

    def test_color_scenes_validates_all_indices_and_updates_unique_scenes(self):
        self.song.scenes += [NS(name="Scene C")]
        for scene in self.song.scenes:
            scene.color_index = 3
        for indices, color in (([0, 3], 7), ([0, -1], 7), ([0, False], 7), ([0, 1.5], 7),
                               ([0], -1), ([0], True), ("0", 7)):
            with self.subTest(indices=indices, color=color), self.assertRaises(ValueError):
                self.call("color_scenes", scene_indices=indices, color_index=color)
        self.assertEqual([s.color_index for s in self.song.scenes], [3, 3, 3])
        self.assertEqual(self.call("color_scenes", scene_indices=[], color_index=7)["updated_count"], 0)
        self.assertEqual(self.live.undo, [])
        self.assertEqual(self.call("color_scenes", scene_indices=[2, 0, 2], color_index=7),
                         {"scene_indices": [2, 0], "color_index": 7, "updated_count": 2,
                          "set_generation": self.generation})
        self.assertEqual([s.color_index for s in self.song.scenes], [7, 3, 7])
        self.assertEqual(self.live.undo, ["begin", "end"])

    def test_native_color_failure_closes_undo_and_batch_reuses_undo_on_retry(self):
        class Scene(NS):
            @property
            def color_index(self):
                return self.color

            @color_index.setter
            def color_index(self, value):
                if self.reject:
                    raise RuntimeError("Native scene color failed")
                self.color = value

        self.song.scenes[:] = [Scene(color=3, reject=False), Scene(color=3, reject=True)]
        with self.assertRaisesRegex(RuntimeError, "Native scene color failed"):
            self.call("color_scenes", scene_indices=[0, 1], color_index=9)
        self.assertEqual([s.color_index for s in self.song.scenes], [9, 3])
        self.assertEqual(self.live.undo, ["begin", "end"])
        self.song.scenes[1].reject = False
        self.live.track.color_index = 4
        self.call("snapshot_mixer", action="save")
        self.live.track.mute = True
        # The fake's default rack has no top-level parameter fixture.
        self.live.track.devices = []
        results = self.call("batch", ops=[
            {"method": "color_scenes", "params": {"scene_indices": [0, 1], "color_index": 8}},
            {"method": "snapshot_mixer", "params": {"action": "restore"}},
            {"method": "find_tracks"},
            {"method": "track_chain_summary", "params": {"track_index": 0}},
        ])["results"]
        self.assertTrue(all("result" in entry for entry in results), results)
        self.assertEqual([s.color_index for s in self.song.scenes], [8, 8])
        self.assertFalse(self.live.track.mute)
        self.assertEqual(self.live.undo, ["begin", "end"] * 2)

    def test_mixer_native_failure_closes_undo_and_retains_snapshot_for_retry(self):
        track = self.live.track
        self.call("snapshot_mixer", action="save")
        track.mute = True
        with patch.object(type(track), "mute", new_callable=lambda: property(lambda _: True), create=True):
            with self.assertRaises(AttributeError):
                self.call("snapshot_mixer", action="restore")
        self.assertEqual(self.live.undo, ["begin", "end"])
        self.call("snapshot_mixer", action="restore")
        self.assertFalse(track.mute)
        self.assertEqual(self.live.undo, ["begin", "end"] * 2)

    def test_python_3_11_syntax(self):
        for path in (REMOTE_SCRIPT / "Ableton_MCP" / "operations.py", __file__):
            with self.subTest(path=path), open(path, encoding="utf-8") as source:
                ast.parse(source.read(), filename=str(path), feature_version=(3, 11))
