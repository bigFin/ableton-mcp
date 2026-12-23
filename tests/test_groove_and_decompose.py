"""Exercise the offline analysis functions with generated PCM, not a live Set."""

import json
import math
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest.mock import patch

from lib.groove_and_decompose import analyze_groove, decompose_audio


RATE = 48_000


def wav(path, pcm, *, rate=RATE, channels=2):
    with wave.open(str(path), "wb") as output:
        output.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        if sys.byteorder != "little":
            pcm.byteswap()
        output.writeframes(pcm.tobytes())


def beat_wav(path, duration, hits):
    pcm = array("h", [0]) * round(RATE * duration)
    for start, freq, length in hits:
        first = round(RATE * start)
        for i in range(round(RATE * length)):
            if 0 <= first + i < len(pcm):
                t = i / RATE
                pcm[first + i] += round(10_000 * math.sin(math.tau * freq * t) * math.exp(-4 * t / length))
    wav(path, pcm, channels=1)


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for offline audio analysis")
class OfflineAudioTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_swing_straight_and_swung(self):
        for expected in (50, 62):
            with self.subTest(swing=expected):
                path = self.root / f"hats-{expected}.wav"
                step, offset = 0.125, 0.23
                delay = (expected - 50) / 50 * step
                hits = [(offset + slot * step + (delay if slot % 2 else 0), 3400, .012) for slot in range(48)]
                # A loud early pickup should not get counted as part of the grid.
                beat_wav(path, 6 + offset, [(.04, 3400, .012), *hits])
                result = analyze_groove(path, bpm=120, offset_s=offset)
                self.assertAlmostEqual(result["swing_ratio_pct"], expected, delta=1.2)
                self.assertEqual(result["onset_count_mid_high"], 48)
                self.assertEqual(result["onset_count_low"], 0)
                self.assertEqual(result["bars_analyzed"], 3)
                self.assertEqual(len(result["step_density_16"]), 16)
                self.assertGreater(min(result["step_density_16"]), .55)
                self.assertEqual(max(result["step_density_16"]), 1)

    def test_laid_back_and_rushing_pocket(self):
        for delay in (.022, -.018):
            with self.subTest(delay=delay):
                path = self.root / "snares.wav"
                beat_wav(path, 4, [(beat * .5 + delay, 1800, .02) for beat in (1, 3, 5, 7)])
                result = analyze_groove(path, bpm=120)
                self.assertAlmostEqual(result["pocket_offset_ms"], delay * 1000, delta=4)
                self.assertEqual(result["onset_count_mid_high"], 4)
                self.assertIsNone(result["swing_ratio_pct"])
                self.assertEqual(result["step_density_16"][4], 1)
                self.assertEqual(result["step_density_16"][12], 1)

    def test_low_pocket_offbeat_kicks_and_monotony(self):
        for offbeat in (False, True):
            with self.subTest(offbeat=offbeat):
                path = self.root / "kick.wav"
                beat_wav(path, 4, [(beat * .5 + .014 + (.25 if offbeat else 0), 65, .067)
                                   for beat in range(8)])
                result = analyze_groove(path, bpm=120)
                self.assertEqual(result["onset_count_low"], 8)
                self.assertAlmostEqual(result["low_pocket_offset_ms"], 14, delta=8)
                self.assertEqual(result["offbeat_kick_ratio"], float(offbeat))
                self.assertEqual(result["monotony_score"], float(not offbeat))

    def test_sustained_sub_does_not_count_as_repeating_kicks(self):
        path = self.root / "sustain.wav"
        pcm = array("h", [0]) * (RATE // 2)
        pcm.extend(round(10_000 * math.sin(math.tau * 55 * i / RATE)) for i in range(2 * RATE))
        wav(path, pcm, channels=1)
        result = analyze_groove(path, bpm=120)
        self.assertEqual(result["onset_count_low"], 1)
        self.assertEqual(result["offbeat_kick_ratio"], 0)
        self.assertLess(result["monotony_score"], .3)

    def test_swung_hats_and_onbeat_kicks_keep_separate_grids(self):
        path = self.root / "drums.wav"
        hats = [(slot * .125 + (.03 if slot % 2 else 0), 3400, .012) for slot in range(32)]
        kicks = [(beat * .5 + .012, 65, .067) for beat in range(8)]
        beat_wav(path, 4, hats + kicks)
        result = analyze_groove(path, bpm=120)
        self.assertAlmostEqual(result["swing_ratio_pct"], 62, delta=1.2)
        self.assertEqual((result["onset_count_low"], result["onset_count_mid_high"]), (8, 32))
        self.assertEqual(result["offbeat_kick_ratio"], 0)
        self.assertEqual(result["monotony_score"], 1)

    def test_crossover_metrics_and_transients(self):
        path = self.root / "mix.wav"
        pcm = array("h")
        # Equal-power tones exercise each crossover output; opposite polarities
        # in the mid & air bands verify the mapping and Mid/Side math.
        for i in range(2 * RATE):
            t = i / RATE
            center = .11 * (math.sin(math.tau * 55 * t) + math.sin(math.tau * 245 * t))
            side = .11 * (math.sin(math.tau * 1450 * t) + math.sin(math.tau * 8500 * t))
            impulse = .65 if i == RATE else 0
            pcm.extend((round(32768 * (center + side + impulse)), round(32768 * (center - side - impulse))))
        wav(path, pcm)
        result = decompose_audio(path, output_dir=self.root / "unused")
        self.assertEqual(result["sample_rate"], RATE)
        self.assertEqual(result["duration_seconds"], 2.0)
        self.assertEqual(result["stems"], {})
        self.assertFalse((self.root / "unused").exists())
        self.assertEqual(set(result["bands"]), {"sub", "low_mid", "mid", "air"})
        for name, band in result["bands"].items():
            with self.subTest(band=name):
                self.assertEqual(set(band), {"rms_dbfs", "peak_dbfs", "crest_db", "correlation",
                                             "mid_rms_dbfs", "side_rms_dbfs", "transient_to_sustain_db"})
                self.assertAlmostEqual(band["rms_dbfs"], 20 * math.log10(.11 / math.sqrt(2)), delta=1)
                self.assertAlmostEqual(band["peak_dbfs"] - band["rms_dbfs"], band["crest_db"])
                in_phase = name in ("sub", "low_mid")
                self.assertAlmostEqual(band["correlation"], 1 if in_phase else -1, delta=.02)
                primary, leak = ("mid_rms_dbfs", "side_rms_dbfs") if in_phase else ("side_rms_dbfs", "mid_rms_dbfs")
                self.assertAlmostEqual(band[primary], band["rms_dbfs"], delta=.1)
                self.assertLess(band[leak], band[primary] - 20)
        self.assertLess(result["bands"]["low_mid"]["transient_to_sustain_db"], 2)
        self.assertGreater(result["bands"]["air"]["transient_to_sustain_db"], 0.3)

        pulse = self.root / "pulse.wav"
        pcm = array("h", [0]) * RATE
        pcm[RATE // 2] = 24_000
        wav(pulse, pcm, channels=1)
        self.assertGreater(decompose_audio(pulse)["bands"]["air"]["transient_to_sustain_db"], 10)

    def test_stems_rate_channels_and_mid_side_samples(self):
        path = self.root / "mix.wav"
        rate = 32_000
        pcm = array("h")
        for i in range(rate):
            mid = round(7000 * math.sin(math.tau * 245 * i / rate))
            side = round(5000 * math.sin(math.tau * 1450 * i / rate))
            pcm.extend((mid + side, mid - side))
        wav(path, pcm, rate=rate)
        root = self.root / "nested" / "stems"
        result = decompose_audio(path, output_dir=root, write_stems=True)
        self.assertEqual(result["bands"], decompose_audio(path)["bands"])
        self.assertEqual(set(result["stems"]), {"sub", "low_mid", "mid_band", "air", "mid", "side"})
        for key, filename in result["stems"].items():
            with self.subTest(stem=key):
                self.assertEqual(Path(filename), root / f"{key}.wav")
                # FFmpeg decodes the float WAV; it will not resample or remix it.
                raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", filename, "-f", "f32le", "pipe:1"])
                mono = key in ("mid", "side")
                self.assertEqual(len(raw), RATE * 4 * (1 if mono else 2))
                if mono:
                    freq, amp = (245, 7000) if key == "mid" else (1450, 5000)
                    observed = struct.unpack_from("<f", raw, 4 * 1000)[0]
                    self.assertAlmostEqual(observed, amp / 32768 * math.sin(math.tau * freq * 1000 / RATE), delta=1e-4)
                else:
                    power = sum(sample * sample for (sample,) in struct.iter_unpack("<f", raw)) / (2 * RATE)
                    band = result["bands"]["mid" if key == "mid_band" else key]
                    self.assertAlmostEqual(10 * math.log10(power), band["rms_dbfs"])
        temporary = decompose_audio(path, write_stems=True)["stems"]
        temporary_root = Path(temporary["sub"]).parent
        self.addCleanup(shutil.rmtree, temporary_root)
        self.assertTrue(all(Path(filename).is_file() for filename in temporary.values()))
        self.assertEqual(len(list(temporary_root.iterdir())), 6)

    def test_silence_and_partial_bar_with_negative_offset(self):
        path = self.root / "silence.wav"
        wav(path, array("h", [0]) * 4800, channels=1)
        groove = analyze_groove(path, bpm=120, offset_s=-1.95)
        self.assertEqual(groove["bars_analyzed"], 2)
        self.assertEqual(groove["step_density_16"], [0] * 16)
        self.assertEqual(groove["onset_count_low"], 0)
        self.assertEqual(groove["onset_count_mid_high"], 0)
        for key in ("swing_ratio_pct", "pocket_offset_ms", "low_pocket_offset_ms"):
            self.assertIsNone(groove[key])
        result = decompose_audio(path)
        self.assertTrue(all(value is None for band in result["bands"].values() for value in band.values()))
        json.dumps([groove, result], allow_nan=False)

    def test_decode_failure_and_export_collision_do_not_leave_partial_stems(self):
        broken = self.root / "broken.wav"
        broken.write_bytes(b"not a WAV")
        root = self.root / "stems"
        with self.assertRaisesRegex(RuntimeError, "FFmpeg failed"):
            decompose_audio(broken, output_dir=root, write_stems=True)
        with self.assertRaisesRegex(RuntimeError, "FFmpeg failed"):
            analyze_groove(broken, bpm=120)
        self.assertFalse(root.exists())
        path = self.root / "valid.wav"
        beat_wav(path, .5, [(0.135, 3000, .01)])
        root.mkdir()
        old_stem = root / "mid.wav"
        old_stem.write_bytes(b"do not overwrite")
        with self.assertRaises(FileExistsError):
            decompose_audio(path, output_dir=root, write_stems=True)
        self.assertEqual(list(root.iterdir()), [old_stem])
        self.assertEqual(old_stem.read_bytes(), b"do not overwrite")
        old_stem.unlink()
        self.assertEqual(len(decompose_audio(path, output_dir=root, write_stems=True)["stems"]), 6)

    def test_invalid_grid_and_missing_dependencies(self):
        path = self.root / "valid.wav"
        beat_wav(path, .2, [(0.025, 3000, .01)])
        for bpm in (0, -60, True, float("nan"), float("inf"), 4000, 5e-324):
            with self.subTest(bpm=bpm), self.assertRaisesRegex(ValueError, "bpm"):
                analyze_groove(path, bpm=bpm)
        for offset in (float("inf"), .2, -.1e30):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "offset_s"):
                analyze_groove(path, bpm=120, offset_s=offset)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            decompose_audio(self.root / "missing.wav")
        with patch.dict("os.environ", {"PATH": ""}), self.assertRaisesRegex(RuntimeError, "not found on PATH"):
            decompose_audio(path)
