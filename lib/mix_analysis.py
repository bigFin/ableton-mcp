"""Offline mastering measurements and profile checks for local audio files."""

import math
import re
import subprocess
import sys
from array import array
from pathlib import Path
from tempfile import TemporaryFile

from .audio import BANDS, FIR_DELAY, RATE, _offset_frames, _validate_bpm

MAX_ANALYSIS_BARS = 4096

_WINDOW = RATE // 20  # 50 ms
_WIDTH = 4  # dry L/R, then sub L/R in the same PCM frame
_FRAME_BYTES = _WIDTH * 4
_SILENCE_POWER = 10 ** (-40 / 10)
_RATIO_LIMIT_DB = 120.0
_EXTRA_BANDS = ((200, 400), (2500, 5000))


def _filter_graph():
    bands = BANDS + _EXTRA_BANDS
    band_inputs = ''.join(f'[in{i}]' for i in range(len(bands)))
    # Normalize to stereo before measuring. Duplicate mono without a pan-law
    # gain change; let FFmpeg downmix other layouts before channel duplication.
    graph = [f'[0:a:0]aresample={RATE},aformat=channel_layouts=mono|stereo,'
             'aeval=exprs=val(0)|val(1):channel_layout=stereo,'
             'asetpts=N/SR/TB,'
             f'asplit={len(bands) + 4}[dry][sub][r128][oversample]{band_inputs}']
    delay = round(FIR_DELAY * RATE)

    def fir(condition):
        # Remove the FIR group delay. Each measurement is also trimmed to
        # the dry length, so the filter's flushed tail never adds silence.
        return (f"firequalizer=gain='if({condition},0,-120)':delay={FIR_DELAY}:accuracy=2,"
                f'atrim=start_sample={delay},asetpts=N/SR/TB')

    # Merge with a dry copy as a length reference, then measure only the
    # filtered channels. amerge concatenates matching stereo layouts in order.
    dry_outputs = ''.join(f'[ref{i}]' for i in range(len(bands)))
    graph.append(f'[dry]asplit={len(bands) + 1}[pcm]{dry_outputs}')
    graph.append(f'[sub]{fir("lt(f,140)")}[sub_lpf]')
    graph.append('[pcm][sub_lpf]amerge=inputs=2[out]')
    for i, (low, high) in enumerate(bands):
        graph.append(f'[in{i}]{fir(f"gte(f,{low})*lt(f,{high})")}[band{i}]')
        graph.append(f'[ref{i}][band{i}]amerge=inputs=2,pan=stereo|c0=c2|c1=c3,'
                     f'astats@band{i}=measure_perchannel=none:measure_overall=RMS_level[stat{i}]')
    graph.append('[r128]ebur128@r128=framelog=info[loudness]')
    # BS.1770-style 4x oversampling, retaining floating point headroom and
    # precise levels for threshold comparisons (ebur128 prints only 0.1 dB).
    # Pad the tail so the resampler has enough input even for very short clips.
    graph.append('[oversample]apad=pad_len=32,aresample=192000,'
                 'astats@true=measure_perchannel=none:measure_overall=Peak_level[true]')
    return ';'.join(graph)


def _decode(path, pcm, *, run=None):
    try:
        source = Path(path).expanduser().absolute()
        if not source.is_file():
            raise ValueError
    except (TypeError, ValueError, OSError, RuntimeError) as exc:
        raise ValueError(f'Not an existing audio file: {path!r}') from exc
    stats = [f'[stat{i}]' for i in range(len(BANDS + _EXTRA_BANDS))] + ['[loudness]', '[true]']
    maps = [arg for label in stats for arg in ('-map', label)]
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-v', 'info', '-xerror',
               '-protocol_whitelist', 'file', '-i', str(source), '-filter_complex_threads', '1',
               '-filter_complex', _filter_graph(), *maps, '-c:a', 'pcm_f32le', '-f', 'null', '-',
               '-map', '[out]', '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1']
    runner = subprocess.run if run is None else run
    try:
        result = runner(command, stdout=pcm, stderr=subprocess.PIPE, check=True, timeout=120)
    except FileNotFoundError as exc:
        raise RuntimeError('FFmpeg is required for mix analysis and was not found on PATH') from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'FFmpeg timed out analyzing {source.name}') from exc
    except subprocess.CalledProcessError as exc:
        lines = exc.stderr.decode(errors='replace').strip().splitlines()
        details = [line for line in lines if not line.startswith(('size=', '[out#'))]
        raise RuntimeError(f'FFmpeg could not analyze {source.name}: {"; ".join(details[-4:]) or exc.returncode}') from exc
    length = pcm.seek(0, 2)
    frames, remainder = divmod(length, _FRAME_BYTES)
    if remainder or not frames:
        raise RuntimeError('FFmpeg returned empty or incomplete stereo PCM')
    return frames, result.stderr.decode(errors='replace')


def _level(power):
    return 10 * math.log10(power) if power > 0 else None


def _ratio_db(numerator, denominator):
    if numerator == denominator == 0:
        return None
    if not numerator or not denominator:
        return _RATIO_LIMIT_DB if numerator else -_RATIO_LIMIT_DB
    value = _level(numerator) - _level(denominator)
    return max(-_RATIO_LIMIT_DB, min(_RATIO_LIMIT_DB, value))


class _Moments:
    def __init__(self):
        self.left = self.right = self.ll = self.rr = self.lr = 0.0

    def add(self, left, right, ll, rr):
        self.left += sum(left)
        self.right += sum(right)
        self.ll += ll
        self.rr += rr
        self.lr += sum(x * y for x, y in zip(left, right))

    def correlation(self, frames, *, floor=0.0):
        ll = self.ll - self.left * self.left / frames
        rr = self.rr - self.right * self.right / frames
        if min(ll, rr) <= floor * frames:
            return None
        lr = self.lr - self.left * self.right / frames
        return max(-1.0, min(1.0, lr / math.sqrt(ll * rr)))


def _windows(pcm, start, stop):
    pcm.seek(start * _FRAME_BYTES)
    for frame in range(start, stop, _WINDOW):
        count = min(_WINDOW, stop - frame)
        values = array('f', pcm.read(count * _FRAME_BYTES))
        if sys.byteorder != 'little':
            values.byteswap()
        yield count, values


def _power(values):
    return sum(x * x for x in values)


def _dry_stats(values):
    left, right = values[0::_WIDTH], values[1::_WIDTH]
    peak = max(max(left), -min(left), max(right), -min(right))
    return left, right, _power(left), _power(right), peak * peak


def _pcm_stats(pcm, frames):
    dry, sub = _Moments(), _Moments()
    peak = silent = windows = 0
    spikiness = None
    for count, values in _windows(pcm, 0, frames):
        left, right, ll, rr, frame_peak = _dry_stats(values)
        dry.add(left, right, ll, rr)
        left, right = values[2::_WIDTH], values[3::_WIDTH]
        sub.add(left, right, _power(left), _power(right))
        power = (ll + rr) / (2 * count)
        peak = max(peak, frame_peak)
        windows += 1
        if power < _SILENCE_POWER:
            silent += 1
        elif math.isfinite(power):
            crest = _ratio_db(frame_peak, power)
            spikiness = crest if spikiness is None else max(spikiness, crest)
    if not all(math.isfinite(value) for value in (dry.ll, dry.rr, sub.ll, sub.rr)):
        raise RuntimeError('Audio contains non-finite samples')

    stereo_energy = (dry.ll + dry.rr) / 2
    mid = max(0.0, (stereo_energy + dry.lr) / 2)
    side = max(0.0, (stereo_energy - dry.lr) / 2)
    sub_floor = max(1e-8, stereo_energy / frames * 1e-5)
    sub_energy = (sub.ll + sub.rr) / 2
    if sub_energy <= sub_floor * frames:
        sub_side_ratio_db = None
    else:
        sub_mid = max(0.0, (sub_energy + sub.lr) / 2)
        sub_side = max(0.0, (sub_energy - sub.lr) / 2)
        side_floor = max(sub_mid, sub_side) * 1e-6
        sub_side_ratio_db = 10 * math.log10(max(side_floor, sub_side) / max(side_floor, sub_mid))
    return ({'sample_peak_dbfs': _level(peak), 'rms_dbfs': _level(stereo_energy / frames),
             'crest_db': _ratio_db(peak, stereo_energy / frames), 'transient_spikiness': spikiness},
            {'correlation': dry.correlation(frames),
             'sub_correlation_140hz': sub.correlation(frames, floor=sub_floor),
             'sub_side_ratio_db': sub_side_ratio_db,
             'mid_side_ratio_db': _ratio_db(mid, side), 'mono_drop_db': _ratio_db(stereo_energy, mid)},
            {'negative_space_ratio': silent / windows})


def _bars(pcm, frames, bpm, offset):
    if offset >= frames:
        raise ValueError('The downbeat offset must be before the end of the audio')
    # Bound the step for very small BPM; no sampled file or offset can span
    # that length. Number bars from the downbeat, even if it precedes the file.
    step = min(2**52, 240 * RATE / bpm)
    bar = max(0, math.floor((-offset + 0.5) / step))
    result = []
    while (start := max(0, round(offset + bar * step))) < frames:
        stop = min(frames, round(offset + (bar + 1) * step))
        bar += 1
        if stop <= start:
            continue
        if len(result) == MAX_ANALYSIS_BARS:
            raise ValueError(f'Per-bar mix analysis is limited to {MAX_ANALYSIS_BARS} bars; '
                             'shorten the input, check bpm, or omit bpm to skip bar analysis')
        energy = peak = silent = windows = 0
        for count, values in _windows(pcm, start, stop):
            _, _, ll, rr, frame_peak = _dry_stats(values)
            energy += (ll + rr) / 2
            peak = max(peak, frame_peak)
            silent += (ll + rr) / (2 * count) < _SILENCE_POWER
            windows += 1
        result.append({'bar': bar, 'rms_dbfs': _level(energy / (stop - start)),
                       'peak_dbfs': _level(peak), 'silence_ratio': silent / windows})
    return result


def _read_stat(pattern, text):
    match = re.search(pattern, text)
    if match is None:
        raise RuntimeError('FFmpeg did not return all requested mix measurements')
    value = float(match[1])
    if value == -math.inf:
        return None
    if not math.isfinite(value):
        raise RuntimeError('FFmpeg reported a non-finite mix measurement')
    return value


def _loudness_stats(log, frames, levels):
    _, _, summary = log.rpartition('Summary:')
    integrated = _read_stat(r'(?m)^\s*I:\s*(\S+)\s+LUFS', summary)
    lra = _read_stat(r'(?m)^\s*LRA:\s*(\S+)\s+LU', summary)
    true_peak = _read_stat(r'\[astats@true [^\]]+\] Peak level dB: (\S+)', log)
    updates = re.findall(r'\[ebur128@r128 [^\]]+\]\s+t:\s*(\S+)[^\n]*?\bS:\s*(\S+)', log)
    short_term = [float(level) for time, level in updates
                  if float(time) >= 3 - 2 / RATE and math.isfinite(float(level))]
    return {'lufs_integrated': integrated if integrated is not None and integrated > -70 else None,
            'lufs_short_term_max': max(short_term, default=None) if levels['rms_dbfs'] is not None else None,
            # Avoid FFmpeg's startup artefact (too few gated short-term blocks).
            'lra': lra if frames >= 4 * RATE and integrated is not None and integrated > -70 else None,
            'true_peak_dbtp': max((x for x in (true_peak, levels['sample_peak_dbfs']) if x is not None),
                                  default=None), **levels}


def _spectral_stats(log, rms):
    names = [f'{low}-{high}' for low, high in BANDS]
    db = [_read_stat(rf'\[astats@band{i} [^\]]+\] RMS level dB: (\S+)', log)
          for i in range(len(BANDS + _EXTRA_BANDS))]
    bands = dict(zip(names, db))
    # Use band power per octave, not total band power: the six bands have
    # different widths. Exclude bands over 30 dB down so stop-band leakage
    # doesn't determine the slope for a sparse or narrowband signal.
    strongest = max((level for level in db[:len(BANDS)] if level is not None), default=-math.inf)
    points = [(math.log2(math.sqrt(low * high)), level - 10 * math.log10(math.log2(high / low)))
              for (low, high), level in zip(BANDS, db) if level is not None and level >= strongest - 30]
    tilt = None
    if len(points) >= 2:
        center = sum(x for x, _ in points) / len(points)
        tilt = sum((x - center) * y for x, y in points) / sum((x - center)**2 for x, _ in points)

    def relative(level):
        if rms is None:
            return None
        return -_RATIO_LIMIT_DB if level is None else max(-_RATIO_LIMIT_DB, min(0.0, level - rms))

    return {'bands_dbfs': bands, 'mud_200_400_db': relative(db[-2]), 'harsh_2k5_5k_db': relative(db[-1]),
            'spectral_tilt_db_per_oct': tilt}


def analyze_audio(path, *, bpm=None, offset_s=0.0, run=None):
    """Measure a local audio file at 48 kHz in stereo without clipping its peaks.

    With BPM, ``offset_s`` marks bar 1's downbeat (4/4). A positive offset
    excludes the pickup from bar stats only; negative offsets and partial
    bars use just the audible file extent. More than 4096 bars raises
    ValueError. File and bar silence ratios count 50 ms windows below
    -40 dBFS RMS, including a final partial window.

    ``transient_spikiness`` is the largest peak-to-RMS gap in dB within any
    non-silent 50 ms window. Mono drop is the RMS loss from averaging L/R;
    mid/side and mono ratios saturate at ±120 dB. Negligible sub levels
    (below -80 dBFS or 50 dB below broadband RMS) do not define correlation
    or sub side-to-mid width. Spectral bands are stereo RMS dBFS; mud and
    harshness are dB relative to broadband RMS, and tilt fits
    octave-normalized levels of bands within 30 dB of the strongest.
    Unavailable measurements use None, including LRA for clips under four
    seconds.
    """
    _validate_bpm(bpm)
    offset = _offset_frames(offset_s, 'offset_s')
    # Spool normalized samples to a temporary file rather than retaining a
    # second copy of a full-length master in memory. Cleanup also covers errors.
    with TemporaryFile() as pcm:
        frames, log = _decode(path, pcm, run=run)
        loudness_levels, stereo, dynamics = _pcm_stats(pcm, frames)
        if bpm is not None:
            dynamics['bars'] = _bars(pcm, frames, bpm, offset)
    return {'duration_s': frames / RATE, 'sample_rate_hz': RATE, 'channels': 2,
            'loudness': _loudness_stats(log, frames, loudness_levels), 'stereo': stereo,
            'spectral': _spectral_stats(log, loudness_levels['rms_dbfs']), 'dynamics': dynamics}


_COMMON = {'true_peak_max_dbtp': -1.0, 'sub_correlation_min': 0.85, 'mono_drop_max_db': 3.0,
           'crest_min_db': 5.0, 'crest_max_db': 14.0, 'lufs_min': -11.0, 'lufs_max': -7.0,
           'mud_max_db': -6.0, 'harshness_max_db': -7.0}
_PROFILES = {
    'club_master': _COMMON,
    'warm_teaser': {**_COMMON, 'crest_min_db': 7.0, 'crest_max_db': 19.0,
                    'lufs_min': -18.0, 'lufs_max': -11.0, 'mud_max_db': -4.5, 'harshness_max_db': -9.0},
    'riddim_space': {**_COMMON, 'crest_min_db': 7.0, 'crest_max_db': 22.0,
                     'lufs_min': -15.0, 'lufs_max': -8.0, 'negative_space_min': 0.25},
    'heavy_rave': {**_COMMON, 'true_peak_max_dbtp': -0.5, 'crest_min_db': 3.5, 'crest_max_db': 11.0,
                   'lufs_min': -9.0, 'lufs_max': -5.0, 'harshness_max_db': -5.0},
}
# Bounds are inclusive. A warning is an invitation to listen, not a veto.
_CHECKS = (
    ('true_peak_headroom', 'loudness', 'true_peak_dbtp', 'fail', None, 'true_peak_max_dbtp',
     'Lower the limiter ceiling or master gain and recheck the exported file.'),
    ('sub_bass_mono', 'stereo', 'sub_correlation_140hz', 'fail', 'sub_correlation_min', None,
     'Check bass polarity and stereo widening; try mono below 140 Hz.'),
    ('mono_compatibility', 'stereo', 'mono_drop_db', 'fail', None, 'mono_drop_max_db',
     'Check the mix in mono and narrow or rebalance elements that cancel.'),
    ('crest_factor_range', 'loudness', 'crest_db', 'fail', 'crest_min_db', 'crest_max_db',
     'If low, ease limiting; if high, tame the strongest peaks before the limiter.'),
    ('loudness_target_range', 'loudness', 'lufs_integrated', 'fail', 'lufs_min', 'lufs_max',
     'Adjust the master level or dynamics toward the target without sacrificing peak headroom.'),
    ('mud_control', 'spectral', 'mud_200_400_db', 'warn', None, 'mud_max_db',
     'Check overlapping instruments at 200–400 Hz before trying a small EQ cut.'),
    ('harshness_control', 'spectral', 'harsh_2k5_5k_db', 'warn', None, 'harshness_max_db',
     'Audition bright elements and try dynamic EQ in the 2.5–5 kHz range if needed.'),
    ('negative_space', 'dynamics', 'negative_space_ratio', 'fail', 'negative_space_min', None,
     'Leave deliberate gaps between phrases or shorten tails that fill the gaps.'),
)


def _thresholds(profile, overrides):
    if not isinstance(profile, str) or profile not in _PROFILES:
        raise ValueError(f'Unknown mix profile {profile!r}; choose from {", ".join(_PROFILES)}')
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError('overrides must be a dictionary of numeric thresholds')
    thresholds = _PROFILES[profile].copy()
    for key, value in (overrides or {}).items():
        if key not in _COMMON and key != 'negative_space_min':
            raise ValueError(f'Unknown mix threshold {key!r}')
        if type(value) not in (int, float) or not -math.inf < value < math.inf:
            raise ValueError(f'{key} must be a finite numeric threshold')
        thresholds[key] = value
    for low, high in (('crest_min_db', 'crest_max_db'), ('lufs_min', 'lufs_max')):
        if thresholds[low] > thresholds[high]:
            raise ValueError(f'{low} must not exceed {high}')
    if not -1 <= thresholds['sub_correlation_min'] <= 1:
        raise ValueError('sub_correlation_min must be between -1 and 1')
    if not 0 <= thresholds.get('negative_space_min', 0) <= 1:
        raise ValueError('negative_space_min must be between 0 and 1')
    return thresholds


def mix_assert(path, *, profile="club_master", bpm=None, offset_s=0.0, overrides=None):
    """Evaluate inclusive mastering targets, with per-call threshold overrides.

    ``expected`` holds the check's ``min`` and/or ``max`` threshold. Severity
    is ``fail`` (blocks the profile) or ``warn`` (review by ear). No measurable
    sub correlation is a warning; missing loudness/peak/crest still fails.
    ``negative_space_min`` is only set by default for ``riddim_space`` but can
    be enabled on other profiles with an override. Warnings do not block a pass.
    """
    thresholds = _thresholds(profile, overrides)
    metrics = analyze_audio(path, bpm=bpm, offset_s=offset_s)
    checks = []
    for name, section, key, severity, low, high, hint in _CHECKS:
        expected = {direction: thresholds[bound] for direction, bound in (('min', low), ('max', high))
                    if bound in thresholds}
        if not expected:
            continue
        actual = metrics[section][key]
        passed = actual is not None and expected.get('min', -math.inf) <= actual <= expected.get('max', math.inf)
        if name == 'sub_bass_mono' and actual is None:
            severity = 'warn'
            hint = 'Not enough signal in both sub channels to measure correlation; check bass balance in mono.'
        checks.append({'name': name, 'passed': passed, 'severity': severity, 'actual': actual,
                       'expected': expected, 'fix_hint': None if passed else hint})
    failed = sum(not check['passed'] and check['severity'] == 'fail' for check in checks)
    warnings = sum(not check['passed'] and check['severity'] == 'warn' for check in checks)
    return {'passed': failed == 0, 'profile': profile, 'failed_count': failed, 'warn_count': warnings,
            'checks': checks, 'metrics': metrics}
