import json
import math
import shutil
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from sys import byteorder
from unittest.mock import patch

from lib.masking import detect_masking


BANDS = ("20-60", "60-120", "120-350", "350-2000", "2000-6000", "6000-20000")


class MaskingTests(unittest.TestCase):
    def test_validates_inputs_before_decoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            existing = folder / "exists.wav"
            existing.touch()
            for paths in (None, str(existing), (existing, existing), [existing], [existing] * 9,
                          [existing, folder / "missing.wav"], [existing, folder], [existing, 17]):
                with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, "paths|audio file"):
                    detect_masking(paths)
            for labels in ("ab", ["only one"], ["valid", 4], ["valid", " "]):
                with self.subTest(labels=labels), self.assertRaisesRegex(ValueError, "labels"):
                    detect_masking([existing, existing], labels=labels)
            for bpm in (False, 0, -1, float("nan"), float("inf"), "120"):
                with self.subTest(bpm=bpm), self.assertRaisesRegex(ValueError, "bpm"):
                    detect_masking([existing, existing], bpm=bpm)


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for masking analysis")
class MaskingAudioTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def tone(self, name, frequency, *, gain=lambda t: 0.4, seconds=1.0, rate=48000, stereo=False):
        path = self.folder / f"{name}.wav"
        pcm = array("h")
        for i in range(round(seconds * rate)):
            t = i / rate
            sample = round(32767 * gain(t) * math.sin(math.tau * frequency * t))
            pcm.append(sample)
            if stereo:
                pcm.append(-sample)
        if byteorder != "little":
            pcm.byteswap()
        with wave.open(str(path), "wb") as writer:
            width = 2 if stereo else 1
            writer.setparams((width, 2, rate, len(pcm) // width, "NONE", "not compressed"))
            writer.writeframes(pcm.tobytes())
        return path

    def test_simultaneous_low_mid_stems_rank_first(self):
        paths = [self.tone("air", 9000), self.tone("rhodes", 240), self.tone("pad", 320)]
        result = detect_masking(paths, labels=["Air", "Keys", "Pad"])
        self.assertEqual(set(result), {"stems", "pairs", "top_conflicts"})
        self.assertEqual(result["stems"][1]["label"], "Keys")
        self.assertEqual(result["stems"][1]["path"], str(paths[1]))
        self.assertEqual(tuple(result["stems"][1]["bands_dbfs"]), BANDS)
        self.assertAlmostEqual(result["stems"][1]["rms_dbfs"], 20 * math.log10(0.4 / math.sqrt(2)), places=2)
        pairs = result["pairs"]
        self.assertEqual([(p["stem_a_index"], p["stem_b_index"]) for p in pairs[:1]], [(1, 2)])
        self.assertEqual({(p["stem_a_index"], p["stem_b_index"]) for p in pairs}, {(0, 1), (0, 2), (1, 2)})
        self.assertEqual(len(pairs), 3)
        scores = [p["overall_masking_score"] for p in pairs]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(0 <= score <= 100 for p in pairs for score in p["band_scores"].values()))
        pair = pairs[0]
        self.assertEqual((pair["stem_a"], pair["stem_b"]), ("Keys", "Pad"))
        self.assertEqual(pair["worst_band"], "120-350")
        self.assertEqual(pair["worst_band_score"], pair["band_scores"]["120-350"])
        self.assertGreater(pair["overall_masking_score"], 85.0)
        self.assertIn("EQ cut", pair["fix_hint"])
        self.assertIsNone(pair["ducking_depth_db"])
        self.assertEqual(result["top_conflicts"], [pair])

    def test_sub_and_air_have_low_masking(self):
        paths = [self.tone("sub", 40), self.tone("air", 9000)]
        result = detect_masking([str(path) for path in paths])
        self.assertEqual([stem["label"] for stem in result["stems"]], ["sub", "air"])
        self.assertLess(result["pairs"][0]["overall_masking_score"], 5.0)
        self.assertEqual(result["top_conflicts"], [])

    def test_eight_stems_rank_all_pairs_and_limit_shortlist(self):
        paths = [self.tone(f"stem{i}", 240 + i * 5, seconds=0.2) for i in range(8)]
        result = detect_masking(paths)
        self.assertEqual(len(result["stems"]), 8)
        self.assertEqual(len(result["pairs"]), 28)
        self.assertEqual(result["top_conflicts"], result["pairs"][:5])
        self.assertTrue(all(pair["overall_masking_score"] > 85 for pair in result["pairs"]))

    def test_same_band_at_different_times_has_low_masking(self):
        early = self.tone("early", 250, gain=lambda t: 0.4 if t < 0.4 else 0.0)
        late = self.tone("late", 250, gain=lambda t: 0.4 if t > 0.6 else 0.0)
        pair, = detect_masking([early, late])["pairs"]
        self.assertLess(pair["band_scores"]["120-350"], 5.0)

    def test_kick_aligned_ducking_vs_steady_or_boosted_bass(self):
        def on_hit(t):
            return int(t * 50) % 25 in (5, 6, 7)

        kick = self.tone("kick", 55, seconds=2, gain=lambda t: 0.7 if on_hit(t) else 0.0)
        clean = self.tone("ducked", 50, seconds=2, gain=lambda t: 0.05 if on_hit(t) else 0.4)
        steady = self.tone("steady", 50, seconds=2)
        boosted = self.tone("boosted", 50, seconds=2, gain=lambda t: 0.8 if on_hit(t) else 0.4)
        result = detect_masking([kick, clean, steady, boosted], bpm=120)
        pairs = {p["stem_b"]: p for p in result["pairs"] if p["stem_a"] == "kick"}
        self.assertAlmostEqual(pairs["ducked"]["ducking_depth_db"], 20 * math.log10(8), delta=0.6)
        self.assertAlmostEqual(pairs["steady"]["ducking_depth_db"], 0.0, delta=0.3)
        self.assertAlmostEqual(pairs["boosted"]["ducking_depth_db"], -20 * math.log10(2), delta=0.6)
        self.assertGreater(pairs["steady"]["overall_masking_score"], pairs["ducked"]["overall_masking_score"])
        self.assertIn("Sidechain", pairs["boosted"]["fix_hint"])

    def test_resampling_stereo_and_partial_final_frame(self):
        mono = self.tone("mono", 240, seconds=0.625)
        stereo = self.tone("opposite-polarity", 240, seconds=0.625, rate=44100, stereo=True)
        result = detect_masking([mono, stereo])
        levels = [s["rms_dbfs"] for s in result["stems"]]
        self.assertAlmostEqual(levels[0], levels[1], delta=0.02)
        self.assertGreater(result["pairs"][0]["overall_masking_score"], 95.0)
        # This is entirely a partial frame. It still contributes to RMS.
        tiny = self.tone("tiny", 250, seconds=0.008)
        self.assertAlmostEqual(detect_masking([tiny, mono])["stems"][0]["rms_dbfs"], levels[0], delta=0.02)

    def test_tempo_limits_eligible_peak_duration(self):
        kick = self.tone("kick", 50, gain=lambda t: 0.7 if 0.2 <= t < 0.32 else 0.0)
        bass = self.tone("bass", 50)
        self.assertAlmostEqual(detect_masking([kick, bass], bpm=120)["pairs"][0]["ducking_depth_db"], 0.0)
        self.assertIsNone(detect_masking([kick, bass], bpm=300)["pairs"][0]["ducking_depth_db"])

    def test_short_stem_end_and_silence_are_not_ducking(self):
        late_kick = self.tone("kick", 50, gain=lambda t: 0.7 if 0.8 <= t < 0.86 else 0.0)
        short_bass = self.tone("short", 50, seconds=0.6)
        silent = self.tone("silent", 50, gain=lambda t: 0.0)
        result = detect_masking([late_kick, short_bass, silent])
        self.assertTrue(all(p["ducking_depth_db"] is None for p in result["pairs"]))
        self.assertIsNone(result["stems"][-1]["rms_dbfs"])
        self.assertTrue(all(level is None for level in result["stems"][-1]["bands_dbfs"].values()))
        self.assertTrue(all(p["overall_masking_score"] == 0.0 for p in result["pairs"] if p["stem_b"] == "silent"))
        json.dumps(result, allow_nan=False)

    def test_runtime_failures_do_not_prevent_retry(self):
        a = self.tone("a", 240)
        b = self.tone("b", 240)
        bad = self.folder / "corrupt.wav"
        bad.write_bytes(b"not a WAV file")
        with self.assertRaisesRegex(RuntimeError, "FFmpeg could not analyze corrupt.wav"):
            detect_masking([a, bad])
        with patch.dict("os.environ", {"PATH": ""}):
            with self.assertRaisesRegex(RuntimeError, "FFmpeg is required"):
                detect_masking([a, b])
        self.assertGreater(detect_masking([a, b])["pairs"][0]["overall_masking_score"], 95.0)
