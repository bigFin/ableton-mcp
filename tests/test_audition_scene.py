import math
import shutil
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, call, patch

from lib import audio


class AuditionSceneTests(unittest.TestCase):
    def setUp(self):
        self.ops = Mock()
        self.ops.read.return_value = {"is_playing": False, "tempo": 120, "tracks": [{"index": 0}], "scenes": [
            {"index": 0, "tempo_enabled": False, "tempo": 80},
            {"index": 1, "tempo_enabled": True, "tempo": 100},
        ]}
        self.ops.capture.return_value = {"artifacts": {"wav": "candidate.wav"}, "metrics": {}}
        self.ops.compare.return_value = {"deltas": {"lufs_integrated": -2.0}}
        self.ops.meter.return_value = {"meters": [{"track_index": 0, "peak_level": 0.5}]}
        self.callbacks = dict(read_set_fn=self.ops.read, play_scene_fn=self.ops.play, stop_fn=self.ops.stop,
                              capture_fn=self.ops.capture, compare_fn=self.ops.compare, sleep_fn=self.ops.sleep)

    def audition(self, scene_index=1, **options):
        return audio.audition_scene(scene_index, **(self.callbacks | options))

    def test_full_audition_with_reference_and_meters(self):
        artifacts = ["spectrogram", "phrase_map", "spectrogram"]
        result = self.audition(bars=16, preroll_beats=2.5, target=127, allow_system_mix=True,
                               artifacts=artifacts, track_indices=[0], meter_fn=self.ops.meter,
                               reference_path="reference.wav")
        self.assertEqual(self.ops.mock_calls, [
            call.read(), call.play(1), call.sleep(1.5),
            call.capture(bars=16, bpm=100, target=127, allow_system_mix=True,
                         artifacts=["spectrogram", "phrase_map", "wav"]),
            call.meter(track_indices=[0]), call.stop(),
            call.compare("candidate.wav", "reference.wav", bpm=100),
        ])
        self.assertEqual(result, {"ok": True, "scene_index": 1, "bars": 16, "bpm": 100,
                                  "capture": self.ops.capture.return_value, "meters": self.ops.meter.return_value,
                                  "comparison": self.ops.compare.return_value})
        self.assertEqual(artifacts, ["spectrogram", "phrase_map", "spectrogram"])

    def test_active_transport_is_untouched_without_interrupt_and_auditioned_with_it(self):
        self.ops.read.return_value["is_playing"] = True
        self.assertEqual(self.audition(), {"ok": False, "outcome": "already_playing", "scene_index": 1, "bars": 8})
        self.assertEqual(self.ops.mock_calls, [call.read()])

        self.ops.reset_mock()
        self.assertTrue(self.audition(interrupt=True)["ok"])
        self.assertEqual(self.ops.mock_calls, [
            call.read(), call.play(1), call.capture(bars=8, bpm=100, target=None, artifacts=[], allow_system_mix=False),
            call.stop(),
        ])

    def test_tempo_precedence(self):
        state = self.ops.read.return_value
        for label, tempo, scene, override, expected in (
            ("explicit", 120, state["scenes"][1], 135, 135),
            ("enabled scene", 120, state["scenes"][1], None, 100),
            ("disabled scene", 120, state["scenes"][0], None, 120),
            ("invalid scene tempo", 128, {"tempo_enabled": True, "tempo": -1}, None, 128),
            ("missing tempos", None, {}, None, 120.0),
        ):
            with self.subTest(label=label):
                state.update(tempo=tempo, scenes=[scene])
                result = self.audition(scene_index=0, bars=1, bpm=override)
                self.assertEqual(result["bpm"], expected)
                self.ops.capture.assert_called_with(bars=1, bpm=expected, target=None,
                                                    artifacts=[], allow_system_mix=False)

    def test_capture_without_wav_skips_comparison(self):
        self.ops.capture.return_value = {"artifacts": {}}
        result = self.audition(reference_path="reference.wav", artifacts=["wav"])
        self.assertEqual(result, {"ok": True, "scene_index": 1, "bars": 8, "bpm": 100,
                                  "capture": self.ops.capture.return_value})
        self.assertEqual(self.ops.capture.call_args.kwargs["artifacts"], ["wav"])
        self.ops.compare.assert_not_called()
        self.ops.stop.assert_called_once_with()

    def test_invalid_inputs_do_not_touch_live(self):
        for name, value in (
            ("scene_index", True), ("scene_index", -1), ("bars", True), ("bars", 0), ("bars", 17),
            ("bpm", False), ("bpm", 0), ("bpm", float("inf")), ("preroll_beats", float("nan")),
            ("preroll_beats", 17), ("interrupt", 1), ("reference_path", " "), ("target", 0),
            ("allow_system_mix", "true"), ("artifacts", ["mp3"]), ("track_indices", [True]),
            ("track_indices", [-1]), ("track_indices", [0] * 129), ("stop_fn", None), ("meter_fn", 1),
        ):
            with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                self.audition(**{name: value})
        self.assertEqual(self.ops.mock_calls, [])

    def test_out_of_range_live_indices_do_not_touch_transport(self):
        with self.assertRaisesRegex(ValueError, "scene_index.*range"):
            self.audition(scene_index=2)
        with self.assertRaisesRegex(ValueError, "track_indices.*range"):
            self.audition(track_indices=[1], meter_fn=self.ops.meter)
        self.assertEqual(self.ops.mock_calls, [call.read(), call.read()])

    def test_failures_before_launch_do_not_stop_transport(self):
        self.ops.read.side_effect = OSError("bridge offline")
        with self.assertRaisesRegex(OSError, "bridge offline"):
            self.audition()
        self.assertEqual(self.ops.mock_calls, [call.read()])

    def test_stop_is_attempted_after_launch_even_on_failure(self):
        full_order = ["read", "play", "sleep", "capture", "meter", "stop", "compare"]
        for stage in full_order[1:]:
            with self.subTest(stage=stage):
                callback = getattr(self.ops, stage)
                callback.side_effect = RuntimeError(f"{stage} failed")
                with self.assertRaisesRegex(RuntimeError, f"{stage} failed"):
                    self.audition(preroll_beats=1, meter_fn=self.ops.meter, reference_path="reference.wav")
                expected = full_order[:full_order.index(stage) + 1]
                if "stop" not in expected:
                    expected.append("stop")
                self.assertEqual([c[0] for c in self.ops.mock_calls], expected)
                self.ops.reset_mock(side_effect=True)

        self.assertTrue(self.audition()["ok"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio measurements")
    def test_default_capture_and_compare_process_a_real_wav(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cycle = b"".join(struct.pack("<hh", value, value) for value in (
            round(4000 * math.sin(math.tau * index / 120)) for index in range(120)
        ))

        def record(path, frames, target, allow_system_mix, run, popen):
            pcm = (cycle * ((frames + 119) // 120))[:frames * 4]
            with wave.open(str(path), "wb") as stream:
                stream.setparams((2, 2, audio.RATE, 0, "NONE", "not compressed"))
                stream.writeframes(pcm)
            return "fixture"

        reference = directory / "reference.wav"
        record(reference, audio.RATE * 2, None, False, None, None)
        capture_audio = audio.capture_audio
        with (patch.object(audio, "record", side_effect=record),
              patch.object(audio, "capture_audio", side_effect=lambda **kw: capture_audio(**kw, cache_dir=directory))):
            result = self.audition(scene_index=0, bars=1, capture_fn=None, compare_fn=None,
                                   reference_path=str(reference))

        self.assertTrue(result["ok"])
        self.assertEqual(result["capture"]["duration_seconds"], 2.0)
        self.assertEqual(result["capture"]["phrase_summary"]["bars"], 1)
        wav_path = result["capture"]["artifacts"]["wav"]
        self.assertEqual(Path(wav_path).read_bytes(), reference.read_bytes())
        self.assertEqual(result["comparison"]["target_path"], wav_path)
        self.assertEqual(result["comparison"]["deltas"]["lufs_integrated"], 0.0)
        self.assertIn("loudness_matched_bands_db", result["comparison"]["deltas"])
        self.ops.stop.assert_called_once_with()
