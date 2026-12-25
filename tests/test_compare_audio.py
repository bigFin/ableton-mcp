import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path

from lib.audio import RATE, compare_audio

ROOT = Path(__file__).resolve().parents[1]
MCP = str(ROOT / "bin/ableton-mcp")
BANDS = ("20-60", "60-120", "120-350", "350-2000", "2000-6000", "6000-20000")


def tone(hz, t, phase=0.0):
    return math.sin(math.tau * hz * t + phase)


class CompareAudioValidationTests(unittest.TestCase):
    def test_invalid_arguments_and_missing_files_raise_clean_value_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_ref = str(Path(directory) / "missing_ref.wav")
            missing_cand = str(Path(directory) / "missing_cand.wav")
            existing = Path(directory) / "exists.wav"
            existing.write_bytes(b"")

            with self.assertRaisesRegex(ValueError, "not both"):
                compare_audio(target_path=str(existing), candidate_path=str(existing), reference_path=str(existing))
            with self.assertRaisesRegex(ValueError, "non-empty string"):
                compare_audio(reference_path=str(existing))
            with self.assertRaisesRegex(ValueError, "reference_path"):
                compare_audio(candidate_path=str(existing), reference_path="")
            with self.assertRaisesRegex(ValueError, "Not an existing candidate audio file"):
                compare_audio(candidate_path=missing_cand, reference_path=str(existing))
            with self.assertRaisesRegex(ValueError, "Not an existing reference audio file"):
                compare_audio(candidate_path=str(existing), reference_path=missing_ref)
            with self.assertRaisesRegex(ValueError, "bpm"):
                compare_audio(candidate_path=str(existing), reference_path=str(existing), bpm=0)
            with self.assertRaisesRegex(ValueError, "phrase_map"):
                compare_audio(candidate_path=str(existing), reference_path=str(existing), phrase_map="yes")


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio comparison")
class CompareAudioMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def wav(self, name, sample, *, seconds=1.0, rate=RATE):
        path = self.folder / f"{name}.wav"
        pcm = array("h")
        for i in range(round(seconds * rate)):
            pcm.extend(round(min(32767, max(-32768, value * 32768))) for value in sample(i / rate))
        if sys.byteorder != "little":
            pcm.byteswap()
        with wave.open(str(path), "wb") as writer:
            writer.setparams((2, 2, rate, 0, "NONE", "not compressed"))
            writer.writeframes(pcm.tobytes())
        return str(path)

    def test_identical_wavs_produce_zero_deltas_and_close_match_summary(self):
        def full_range(t):
            v = 0.25 * tone(80, t) + 0.20 * tone(1000, t) + 0.10 * tone(10000, t)
            return v, v

        ref = self.wav("ref", full_range, seconds=1.5)
        result = compare_audio(reference_path=ref, candidate_path=ref)
        deltas = result["deltas"]
        self.assertEqual(result["target_path"], result["candidate_path"])
        self.assertEqual(deltas["lufs_delta_db"], 0.0)
        self.assertEqual(deltas["lufs_integrated"], 0.0)
        self.assertEqual(deltas["true_peak_delta_db"], 0.0)
        self.assertEqual(deltas["crest_delta_db"], 0.0)
        self.assertEqual(deltas["crest_factor_db"], 0.0)
        self.assertEqual(deltas["stereo_correlation_delta"], 0.0)
        self.assertEqual(deltas["low_end_side_delta_db"], 0.0)
        self.assertEqual(deltas["duration_delta_s"], 0.0)
        self.assertEqual(tuple(deltas["raw_bands_db"]), BANDS)
        self.assertEqual(tuple(deltas["loudness_matched_bands_db"]), BANDS)
        for band in BANDS:
            self.assertEqual(deltas["raw_bands_db"][band], 0.0)
            self.assertEqual(deltas["loudness_matched_bands_db"][band], 0.0)
        self.assertEqual(len(result["summary"]), 1)
        self.assertIn("closely matches", result["summary"][0].lower())
        json.dumps(result, allow_nan=False)

    def test_minus_6db_scaled_wav_tracks_lufs_peak_and_loudness_matched_bands(self):
        def base(t, gain):
            v = gain * (0.35 * tone(80, t) + 0.25 * tone(1000, t) + 0.15 * tone(10000, t))
            return v, v

        ref = self.wav("ref_full", lambda t: base(t, 1.0), seconds=1.5)
        cand = self.wav("cand_minus6", lambda t: base(t, 0.5), seconds=1.5)
        result = compare_audio(reference_path=ref, candidate_path=cand)
        deltas = result["deltas"]
        self.assertAlmostEqual(deltas["lufs_delta_db"], -6.02, delta=0.25)
        self.assertAlmostEqual(deltas["true_peak_delta_db"], -6.02, delta=0.25)
        self.assertAlmostEqual(deltas["crest_delta_db"], 0.0, delta=0.15)
        self.assertAlmostEqual(deltas["raw_bands_db"]["60-120"], -6.02, delta=0.25)
        self.assertAlmostEqual(deltas["loudness_matched_bands_db"]["60-120"], 0.0, delta=0.25)
        self.assertAlmostEqual(deltas["loudness_matched_bands_db"]["350-2000"], 0.0, delta=0.25)
        self.assertAlmostEqual(deltas["loudness_matched_bands_db"]["6000-20000"], 0.0, delta=0.25)
        self.assertTrue(any("quieter than reference" in line for line in result["summary"]), result["summary"])
        self.assertTrue(any("headroom" in line for line in result["summary"]), result["summary"])
        self.assertFalse(any("lighter than reference" in line or "heavier than reference" in line
                             for line in result["summary"]), result["summary"])

    def test_high_cut_wav_reports_negative_high_band_delta(self):
        def bright(t):
            v = 0.25 * tone(80, t) + 0.20 * tone(1000, t) + 0.18 * tone(10000, t)
            return v, v

        def dark(t):
            v = 0.25 * tone(80, t) + 0.20 * tone(1000, t) + 0.02 * tone(10000, t)
            return v, v

        ref = self.wav("bright_ref", bright, seconds=1.5)
        cand = self.wav("high_cut_cand", dark, seconds=1.5)
        result = compare_audio(reference_path=ref, candidate_path=cand)
        deltas = result["deltas"]
        self.assertLess(deltas["raw_bands_db"]["6000-20000"], -15.0)
        self.assertLess(deltas["loudness_matched_bands_db"]["6000-20000"], -12.0)
        self.assertTrue(
            any("6000-20000" in line and "lighter than reference" in line for line in result["summary"]),
            result["summary"],
        )

    def test_low_end_stereo_width_and_duration_deltas(self):
        def wide_low_ref(t):
            mid = 0.25 * tone(80, t) + 0.20 * tone(1000, t)
            sub_side = 0.20 * tone(80, t, math.pi / 2)
            return mid + sub_side, mid - sub_side

        def tight_low_cand(t):
            mid = 0.25 * tone(80, t) + 0.20 * tone(1000, t)
            return mid, mid

        ref = self.wav("wide_low_ref", wide_low_ref, seconds=1.0)
        cand = self.wav("tight_low_cand", tight_low_cand, seconds=2.0)
        result = compare_audio(reference_path=ref, candidate_path=cand)
        deltas = result["deltas"]
        self.assertLess(deltas["low_end_side_delta_db"], -20.0)
        self.assertGreater(deltas["sub_stereo_correlation"], 0.5)
        self.assertAlmostEqual(deltas["duration_delta_s"], 1.0, places=3)
        self.assertTrue(any("tighter mono low-end" in line for line in result["summary"]), result["summary"])
        self.assertTrue(any("longer than reference" in line for line in result["summary"]), result["summary"])

    def test_silent_files_are_json_safe(self):
        silent = self.wav("silent", lambda t: (0.0, 0.0), seconds=0.5)
        result = compare_audio(reference_path=silent, candidate_path=silent)
        self.assertIsNone(result["deltas"]["lufs_delta_db"])
        self.assertIsNone(result["deltas"]["low_end_side_delta_db"])
        self.assertEqual(result["deltas"]["duration_delta_s"], 0.0)
        json.dumps(result, allow_nan=False)

    def test_mcp_rpc_compare_audio_supports_candidate_path_and_clean_errors(self):
        ref = self.wav("rpc_ref", lambda t: (0.3 * tone(80, t) + 0.2 * tone(1000, t),) * 2, seconds=1.0)
        cand = self.wav("rpc_cand", lambda t: (0.15 * tone(80, t) + 0.1 * tone(1000, t),) * 2, seconds=1.0)
        missing = str(self.folder / "does_not_exist.wav")
        requests = [
            {"id": 1, "jsonrpc": "2.0", "method": "tools/list"},
            {"id": 2, "jsonrpc": "2.0", "method": "tools/call",
             "params": {"name": "compare_audio", "arguments": {"reference_path": ref, "candidate_path": cand}}},
            {"id": 3, "jsonrpc": "2.0", "method": "tools/call",
             "params": {"name": "compare_audio", "arguments": {"reference_path": ref, "candidate_path": missing}}},
            {"id": 4, "jsonrpc": "2.0", "method": "tools/call",
             "params": {"name": "compare_audio", "arguments": {
                 "reference_path": ref, "target_path": cand, "candidate_path": cand,
             }}},
        ]
        reply = subprocess.run(
            [MCP],
            env=os.environ | {"HOME": str(self.folder)},
            text=True,
            input="\n".join(map(json.dumps, requests)),
            capture_output=True,
            check=True,
            timeout=60,
        )
        responses = [json.loads(line)["result"] for line in reply.stdout.splitlines()]
        tools = {tool["name"]: tool for tool in responses[0]["tools"]}
        self.assertIn("compare_audio", tools)
        props = tools["compare_audio"]["inputSchema"]["properties"]
        self.assertIn("reference_path", props)
        self.assertIn("candidate_path", props)
        self.assertIn("target_path", props)
        self.assertTrue(tools["compare_audio"]["annotations"]["readOnlyHint"])

        self.assertFalse(responses[1].get("isError"), responses[1])
        payload = json.loads(responses[1]["content"][0]["text"])
        self.assertAlmostEqual(payload["deltas"]["lufs_delta_db"], -6.02, delta=0.25)
        self.assertIn("summary", payload)
        self.assertTrue(any("quieter than reference" in line for line in payload["summary"]))

        self.assertTrue(responses[2].get("isError"))
        self.assertIn("Not an existing candidate audio file", responses[2]["content"][0]["text"])

        self.assertTrue(responses[3].get("isError"))
        self.assertIn("either target_path or candidate_path", responses[3]["content"][0]["text"])
