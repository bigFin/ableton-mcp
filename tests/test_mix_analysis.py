import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest.mock import patch

from lib.mix_analysis import analyze_audio, mix_assert


RATE = 48000
BANDS = ('20-60', '60-120', '120-350', '350-2000', '2000-6000', '6000-20000')


def tone(hz, time, phase=0.0):
    return math.sin(math.tau * hz * time + phase)


def checks(report):
    return {check['name']: check for check in report['checks']}


class MixAnalysisInputTests(unittest.TestCase):
    def test_bad_arguments_fail_before_decoding(self):
        for bpm in (False, 0, -1, math.inf, math.nan, '120', 1e8):
            with self.subTest(bpm=bpm), self.assertRaisesRegex(ValueError, 'bpm'):
                analyze_audio('unused.wav', bpm=bpm)
        for offset in (False, math.inf, math.nan, '0'):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, 'offset_s'):
                analyze_audio('unused.wav', offset_s=offset)
        with self.assertRaisesRegex(ValueError, 'Unknown mix profile'):
            mix_assert('unused.wav', profile='missing')
        for overrides in ([], {'typo': 0}, {'crest_min_db': 18}, {'lufs_min': -6},
                          {'sub_correlation_min': 2}, {'negative_space_min': -0.1},
                          {'true_peak_max_dbtp': math.nan}, {'mud_max_db': False}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                mix_assert('unused.wav', overrides=overrides)


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required for mix analysis')
class MixAudioTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def wav(self, name, sample, *, seconds=1, rate=RATE, channels=2):
        path = self.folder / f'{name}.wav'
        pcm = array('h')
        for i in range(round(seconds * rate)):
            pcm.extend(round(min(32767, max(-32768, value * 32768))) for value in sample(i / rate))
        if sys.byteorder != 'little':
            pcm.byteswap()
        with wave.open(str(path), 'wb') as writer:
            writer.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
            writer.writeframes(pcm.tobytes())
        return path

    def test_mono_sub_with_wide_top_preserves_full_and_sub_statistics(self):
        def signal(t):
            bass = 0.48 * tone(80, t)
            top = 0.24 * tone(930, t)
            return bass + top, bass - top

        path = self.wav('mono sub and wide top', signal, seconds=6)
        report = analyze_audio(path)
        self.assertEqual((report['duration_s'], report['sample_rate_hz'], report['channels']), (6, 48000, 2))
        self.assertNotIn('bars', report['dynamics'])
        self.assertEqual(report['dynamics']['negative_space_ratio'], 0)
        loudness = report['loudness']
        self.assertAlmostEqual(loudness['rms_dbfs'], 10 * math.log10((0.48**2 + 0.24**2) / 2), places=3)
        self.assertAlmostEqual(loudness['sample_peak_dbfs'], 20 * math.log10(0.72), places=2)
        self.assertGreater(loudness['true_peak_dbtp'], -3)
        self.assertLess(loudness['true_peak_dbtp'], -2)
        self.assertGreater(loudness['crest_db'], 5)
        self.assertAlmostEqual(loudness['transient_spikiness'], loudness['crest_db'], places=2)
        self.assertAlmostEqual(loudness['lufs_integrated'], loudness['lufs_short_term_max'], delta=0.1)
        self.assertAlmostEqual(loudness['lra'], 0, delta=0.2)
        stereo = report['stereo']
        self.assertAlmostEqual(stereo['correlation'], 0.6, places=3)
        self.assertGreater(stereo['sub_correlation_140hz'], 0.99)
        self.assertAlmostEqual(stereo['mid_side_ratio_db'], 20 * math.log10(2), places=3)
        self.assertAlmostEqual(stereo['mono_drop_db'], 10 * math.log10(1.25), places=3)
        spectral = report['spectral']
        bands = spectral['bands_dbfs']
        self.assertEqual(tuple(bands), BANDS)
        self.assertGreater(bands['60-120'], bands['350-2000'])
        self.assertGreater(bands['350-2000'], bands['120-350'] + 20)
        self.assertLess(spectral['spectral_tilt_db_per_oct'], 0)
        self.assertLess(spectral['mud_200_400_db'], -20)
        self.assertLess(spectral['harsh_2k5_5k_db'], -20)
        result = mix_assert(path)
        self.assertTrue(result['passed'], result['checks'])
        self.assertEqual((result['failed_count'], result['warn_count']), (0, 0))

    def test_out_of_phase_sub_fails_even_when_upper_band_masks_full_correlation(self):
        def signal(t):
            bass = 0.12 * tone(60, t)
            top = 0.42 * tone(900, t)
            return top + bass, top - bass

        path = self.wav('opposite sub', signal)
        result = mix_assert(path)
        stereo = result['metrics']['stereo']
        self.assertGreater(stereo['correlation'], 0.8)
        self.assertLess(stereo['sub_correlation_140hz'], -0.99)
        self.assertFalse(checks(result)['sub_bass_mono']['passed'])
        self.assertTrue(checks(result)['mono_compatibility']['passed'])
        self.assertFalse(result['passed'])

        canceled = self.wav('canceled', lambda t: (0.4 * tone(80, t), -0.4 * tone(80, t)))
        result = mix_assert(canceled)
        self.assertEqual(result['metrics']['stereo']['mono_drop_db'], 120)
        self.assertFalse(checks(result)['mono_compatibility']['passed'])
        self.assertFalse(result['passed'])
        json.dumps(result, allow_nan=False)

    def test_clipping_and_intersample_peaks_fail_headroom(self):
        path = self.wav('clipped sine', lambda t: (1.3 * tone(440, t),) * 2)
        for profile in ('club_master', 'warm_teaser', 'riddim_space', 'heavy_rave'):
            with self.subTest(profile=profile):
                result = mix_assert(path, profile=profile)
                self.assertEqual(result['profile'], profile)
                peak = checks(result)['true_peak_headroom']
                self.assertEqual(peak['severity'], 'fail')
                self.assertFalse(peak['passed'])
                self.assertEqual(peak['expected'], {'max': -0.5 if profile == 'heavy_rave' else -1.0})
                self.assertIn('limiter', peak['fix_hint'])
                self.assertEqual(result['metrics']['loudness']['sample_peak_dbfs'], 0)
        path = self.wav('inter-sample sine', lambda t: (tone(12000, t, math.pi / 4),) * 2)
        result = mix_assert(path, overrides={'true_peak_max_dbtp': -0.5, 'sub_correlation_min': 0.9})
        self.assertAlmostEqual(result['metrics']['loudness']['sample_peak_dbfs'], -3.01, places=2)
        self.assertGreater(result['metrics']['loudness']['true_peak_dbtp'], -0.5)
        self.assertFalse(checks(result)['true_peak_headroom']['passed'])
        self.assertEqual(checks(result)['sub_bass_mono']['expected'], {'min': 0.9})

    def test_spectral_warnings_do_not_block_and_overrides_do_not_mutate_profiles(self):
        def signal(t):
            return (0.28 * tone(280, t) + 0.28 * tone(3500, t) + 0.15 * tone(80, t),) * 2

        path = self.wav('mud and harshness', signal)
        overrides = {'lufs_max': -5, 'crest_min_db': 3}
        result = mix_assert(path, profile='warm_teaser', overrides=overrides)
        self.assertTrue(result['passed'], result['checks'])
        self.assertEqual(result['failed_count'], 0)
        self.assertEqual(result['warn_count'], 2)
        self.assertFalse(checks(result)['mud_control']['passed'])
        self.assertFalse(checks(result)['harshness_control']['passed'])
        self.assertEqual(checks(result)['mud_control']['severity'], 'warn')
        self.assertGreater(result['metrics']['spectral']['mud_200_400_db'], -4.5)
        self.assertGreater(result['metrics']['spectral']['harsh_2k5_5k_db'], -9)
        self.assertEqual(checks(mix_assert(path, profile='warm_teaser'))['loudness_target_range']['expected'],
                         {'min': -18.0, 'max': -11.0})
        self.assertEqual(overrides, {'lufs_max': -5, 'crest_min_db': 3})

    def test_loudness_range_and_short_term_max_track_a_level_change(self):
        path = self.wav('quiet then loud', lambda t: ((0.08 if t < 6 else 0.32) * tone(1000, t),) * 2,
                        seconds=12)
        levels = analyze_audio(path)['loudness']
        self.assertAlmostEqual(levels['lra'], 20 * math.log10(4), delta=0.2)
        self.assertGreater(levels['lufs_short_term_max'], levels['lufs_integrated'] + 1)
        self.assertAlmostEqual(levels['transient_spikiness'], 10 * math.log10(2), places=2)
        self.assertGreater(levels['crest_db'], levels['transient_spikiness'] + 2)

    def test_sparse_riddim_bars_use_offset_and_actual_partial_audio(self):
        def signal(t):
            gain = 0.4 if 0.25 <= t < 0.75 or 2.25 <= t < 2.5 else 0
            return (gain * tone(80, t),) * 2

        path = self.wav('sparse', signal, seconds=4.5)
        report = mix_assert(path, profile='riddim_space', bpm=120, offset_s=0.25,
                            overrides={'lufs_min': -40})
        dynamics = report['metrics']['dynamics']
        self.assertAlmostEqual(dynamics['negative_space_ratio'], 1 - 0.75 / 4.5)
        self.assertTrue(checks(report)['negative_space']['passed'])
        bars = dynamics['bars']
        self.assertEqual([bar['bar'] for bar in bars], [1, 2, 3])
        self.assertEqual([bar['silence_ratio'] for bar in bars], [0.75, 0.875, 1.0])
        self.assertAlmostEqual(bars[0]['rms_dbfs'], 10 * math.log10(0.4**2 / 2 * 0.25), places=3)
        self.assertAlmostEqual(bars[1]['peak_dbfs'], 20 * math.log10(0.4), places=3)
        self.assertIsNone(bars[2]['rms_dbfs'])
        self.assertIsNone(bars[2]['peak_dbfs'])
        shifted = analyze_audio(path, bpm=120, offset_s=-2.25)
        self.assertEqual([bar['bar'] for bar in shifted['dynamics']['bars']], [2, 3, 4])
        self.assertAlmostEqual(shifted['dynamics']['bars'][0]['silence_ratio'], 1 - 0.5 / 1.75)
        dense = self.wav('no gaps', lambda t: (0.4 * tone(80, t),) * 2)
        self.assertFalse(checks(mix_assert(dense, profile='riddim_space'))['negative_space']['passed'])
        self.assertNotIn('negative_space', checks(mix_assert(dense)))

    def test_silence_and_very_short_audio_are_json_safe(self):
        path = self.wav('silence', lambda t: (0, 0), seconds=1 / RATE)
        result = mix_assert(path, bpm=120)
        self.assertFalse(result['passed'])
        self.assertEqual(result['metrics']['duration_s'], 1 / RATE)
        self.assertTrue(all(value is None for value in result['metrics']['loudness'].values()))
        self.assertTrue(all(value is None for value in result['metrics']['stereo'].values()))
        self.assertEqual(result['metrics']['dynamics']['negative_space_ratio'], 1)
        self.assertEqual(result['metrics']['dynamics']['bars'][0]['silence_ratio'], 1)
        json.dumps(result, allow_nan=False)
        path = self.wav('short signal', lambda t: (0.4 * tone(80, t),) * 2, seconds=0.15)
        metrics = analyze_audio(path)
        self.assertIsNone(metrics['loudness']['lufs_integrated'])
        self.assertIsNone(metrics['loudness']['lufs_short_term_max'])
        self.assertIsNone(metrics['loudness']['lra'])
        self.assertAlmostEqual(metrics['loudness']['true_peak_dbtp'], -7.96, delta=0.03)
        self.assertGreater(metrics['stereo']['correlation'], 0.99)

    def test_bar_cap_rejects_excess_and_allows_normal_bpm_retry(self):
        # The maximum valid BPM puts 16 samples in each 4/4 bar.
        bar_frames = 16
        bpm = 240 * RATE / bar_frames
        path = self.wav('bar cap', lambda t: (0, 0), seconds=4097 * bar_frames / RATE)

        with self.assertRaisesRegex(ValueError, 'limited to 4096 bars'):
            analyze_audio(path, bpm=bpm)
        bars = analyze_audio(path, bpm=120)['dynamics']['bars']
        self.assertEqual([bar['bar'] for bar in bars], [1])

        bars = analyze_audio(path, bpm=bpm, offset_s=bar_frames / RATE)['dynamics']['bars']
        self.assertEqual(len(bars), 4096)
        self.assertEqual((bars[0]['bar'], bars[-1]['bar']), (1, 4096))

    def test_mp3_flac_stereo_and_non_48khz_mono(self):
        path = self.wav('mono 44k', lambda t: (0.4 * tone(80, t),), rate=44100, channels=1)
        baseline = analyze_audio(path)
        self.assertAlmostEqual(baseline['loudness']['rms_dbfs'], 20 * math.log10(0.4 / math.sqrt(2)), places=2)
        self.assertEqual(baseline['stereo']['correlation'], 1)
        for suffix in ('flac', 'mp3'):
            with self.subTest(format=suffix):
                target = self.folder / f'transcoded.{suffix}'
                subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-ac', '2', str(target)], check=True)
                metrics = analyze_audio(target)
                self.assertAlmostEqual(metrics['duration_s'], 1.0, delta=0.03)
                self.assertEqual((metrics['sample_rate_hz'], metrics['channels']), (48000, 2))
                self.assertGreater(metrics['stereo']['sub_correlation_140hz'], 0.99)
                self.assertLess(abs(metrics['loudness']['rms_dbfs'] - baseline['loudness']['rms_dbfs']), 4)

    def test_decode_errors_and_out_of_range_bar_offset_allow_retry(self):
        missing = self.folder / 'missing.wav'
        with self.assertRaisesRegex(ValueError, 'existing audio file'):
            analyze_audio(missing)
        bad = self.folder / 'bad.wav'
        bad.write_bytes(b'not wave audio')
        with self.assertRaisesRegex(RuntimeError, 'FFmpeg could not analyze bad.wav'):
            analyze_audio(bad)
        path = self.wav('valid', lambda t: (0.4 * tone(80, t),) * 2)
        for exc, match in ((FileNotFoundError(), 'not found on PATH'),
                           (subprocess.TimeoutExpired('ffmpeg', 120), 'timed out')):
            with patch('lib.mix_analysis.subprocess.run', side_effect=exc):
                with self.assertRaisesRegex(RuntimeError, match):
                    analyze_audio(path)
        with self.assertRaisesRegex(ValueError, 'before the end'):
            analyze_audio(path, bpm=120, offset_s=1)
        self.assertAlmostEqual(analyze_audio(path, bpm=120)['duration_s'], 1)
