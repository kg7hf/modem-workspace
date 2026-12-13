#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Measure current PathSim composition; this is not historical calibration."""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import platform
from pathlib import Path
import struct
import subprocess
import tempfile
import wave

SCHEMA = 'pathsim-composition/1'
PROFILE = {'sample_rate': 8000, 'seconds': 600, 'trim_seconds': 2, 'seed': 4242,
           'geometries': [[2.0, 1.0], [5.0, 5.0]], 'power_definition': 'abs(complex_tap)**2',
           'split_tolerance': 0.02, 'minimum_power_cv': 0.5,
           'stimulus': {'generator': 'NumPy default_rng normal then real FFT band selection', 'seed': 1,
                        'band_hz': [300, 3000], 'peak': 0.25, 'pcm': 'truncate times 32767 to PCM16'},
           'snr_probe': {'seconds': 60, 'tone_hz': 1500, 'peak': 0.25, 'commanded_db': 7.0,
                         'noise_band_hz': [300, 3300], 'psd': 'one-sided Hann 1s nonoverlapping, upper bin exclusive'}}
FS = 8000


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha256(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def composition_pass(case):
    split, cvs = case['power_split'], case['fading_cv']
    require(len(split) == len(cvs) == 2 and all(finite(x) for x in split + cvs), 'invalid composition values')
    return (abs(sum(split) - 1.0) < 1e-9 and all(abs(x - 0.5) < 0.02 for x in split)
            and min(cvs) > 0.5)


def validate_report(report, executable, offset=-0.40):
    """Check current composition and executable identity, never certify delivered SNR."""
    def finite_tree(value):
        if isinstance(value, float):
            require(math.isfinite(value), 'nonfinite report value')
        elif isinstance(value, dict):
            for child in value.values(): finite_tree(child)
        elif isinstance(value, list):
            for child in value: finite_tree(child)
    finite_tree(report)
    require(report['schema'] == SCHEMA and report['profile'] == PROFILE, 'unsupported qualification profile')
    require(report['instrument']['sha256'] == sha256(executable), 'qualification executable differs')
    cases = report['composition']['cases']
    require(len(cases) == 2, 'qualification needs both fixed geometries')
    for case, geometry in zip(cases, PROFILE['geometries']):
        require([case['delay_ms'], case['spread_hz']] == geometry, 'qualification geometry differs')
        require(case['samples'] == (PROFILE['seconds'] - PROFILE['trim_seconds']) * FS,
                'qualification interval differs')
        require(composition_pass(case), 'path power balance or fading check failed')
        require(case['passed'] is True, 'case recorded failure')
        for field, limit in [('maximum_pcm_error', 2.0 / 32768), ('maximum_sum_error', 1e-10), ('maximum_product_error', 1e-10)]:
            require(finite(case[field]) and 0 <= case[field] <= limit, 'trace error exceeds reconstruction bound')
        require(type(case['clipped_samples']) is int and 0 <= case['clipped_samples'] <= PROFILE['seconds'] * FS,
                'invalid clipping count')
        require(case['trace_matches_audio'] is True and case['trace_products_match'] is True,
                'trace does not agree with audio/composition')
    require(report['composition']['passed'] is True, 'qualification recorded failure')
    snr = report['snr_measurement']
    require(snr['commanded_db'] == 7.0 and snr['segments'] == 58 and
            finite(snr['campaign_offset_db']) and snr['campaign_offset_db'] == offset,
            'SNR probe or campaign offset differs')
    for name in ('measured_db_300_to_3300_hz', 'measured_delivery_offset_db', 'residual_with_campaign_offset_db',
                 'signal_power', 'noise_power_3000_hz', 'maximum_pcm_error'):
        require(finite(snr[name]), 'missing finite SNR measurement')
    require(snr['signal_power'] > 0 and snr['noise_power_3000_hz'] > 0 and 0 <= snr['maximum_pcm_error'] <= 2.0 / 32768,
            'invalid SNR power or PCM agreement')
    require(abs(snr['measured_delivery_offset_db'] - (snr['measured_db_300_to_3300_hz'] - 7.0)) < 1e-9 and
            abs(snr['residual_with_campaign_offset_db'] - (snr['measured_delivery_offset_db'] + offset)) < 1e-9,
            'inconsistent informational SNR residual')
    require(type(snr['clipped_samples']) is int and 0 <= snr['clipped_samples'] <= 60 * FS, 'invalid SNR clipping count')
    return {'scope': 'current composition only; SNR is informational',
            'instrument_sha256': report['instrument']['sha256'], 'cases': cases,
            'snr_measurement': report['snr_measurement']}


def read_exact(source, size):
    data = source.read(size)
    require(len(data) == size, 'truncated PathSim trace')
    return data


def trace_header(source):
    require(read_exact(source, 8) == b'M110PTr1', 'unsupported PathSim trace magic')
    version, fs, block, seed, snr, noise, rms, count = struct.unpack('<iiiIdidi', read_exact(source, 40))
    require(version == 1 and fs == FS and block == 2048 and count in (0, 2), 'unsupported trace layout')
    require(seed == PROFILE['seed'] and noise == 1 and finite(snr) and finite(rms), 'unexpected trace settings')
    paths = [struct.unpack('<didd', read_exact(source, 28)) for _ in range(count)]
    require(all(all(finite(v) for v in path) for path in paths), 'nonfinite path settings')
    return {'block': block, 'paths': paths, 'snr': snr, 'seed': seed}


def inspect_trace(trace, wav, seconds, geometry=None):
    """Stream fixed-size trace blocks and compare every valid sample with PCM output.

    Tap power is measured after the two-second trim. The WAV allows two PCM16
    quantization steps for the simulator's float-to-integer conversion. Internal
    trace arithmetic has a separate absolute tolerance; neither is a model proof.
    """
    import numpy as np
    total = seconds * FS
    trim = PROFILE['trim_seconds'] * FS
    powers = np.zeros(2); squares = np.zeros(2); measured = 0
    max_pcm = max_sum = max_product = 0.0
    clipped = 0
    clean_parts, noise_parts = [], []
    with Path(trace).open('rb') as source, wave.open(str(wav), 'rb') as audio:
        require(audio.getnchannels() == 1 and audio.getsampwidth() == 2 and
                audio.getframerate() == FS and audio.getnframes() == total, 'unexpected output WAV format/length')
        header = trace_header(source); paths = header['paths']; count = len(paths)
        if geometry is None:
            require(count == 0 and header['snr'] == 7.0, 'SNR probe settings differ')
        else:
            delay, spread = geometry
            require(paths == [(0.0, 0, spread, 0.0), (delay, int(8 * delay), spread, 0.0)]
                    and header['snr'] == 60.0, 'composition probe settings differ')
        cursor = index = 0
        while cursor < total:
            actual_index, n, gain = struct.unpack('<iid', read_exact(source, 16))
            require(actual_index == index and n == header['block'] and finite(gain), 'invalid trace block')
            values = np.frombuffer(read_exact(source, n * (count * 6 + 2) * 8), dtype='<f8').reshape(n, -1)
            require(np.isfinite(values).all(), 'nonfinite trace samples')
            valid = min(n, total - cursor); values = values[:valid]
            pcm = np.frombuffer(audio.readframes(valid), dtype='<i2').astype(np.float64) / 32768.0
            y, noise = values[:, -1], values[:, -2]
            clipped += int(np.count_nonzero(np.abs(y) > 1.0))
            expected_pcm = np.trunc(np.clip(y, -1.0, 1.0) * 32767.0) / 32768.0
            max_pcm = max(max_pcm, float(np.max(np.abs(expected_pcm - pcm))))
            start = max(0, trim - cursor)
            if count:
                xp = values[:, :2*count:2] + 1j * values[:, 1:2*count:2]
                hx = values[:, 2*count:4*count:2] + 1j * values[:, 2*count+1:4*count:2]
                tap = values[:, 4*count:6*count:2] + 1j * values[:, 4*count+1:6*count:2]
                max_product = max(max_product, float(np.max(np.abs(hx - xp * tap))))
                max_sum = max(max_sum, float(np.max(np.abs(y - (gain * hx.real.sum(axis=1) + noise)))))
                p = np.abs(tap[start:]) ** 2
                powers += p.sum(axis=0); squares += (p*p).sum(axis=0); measured += len(p)
            else:
                clean_parts.append((y - noise)[start:].copy()); noise_parts.append(noise[start:].copy())
            cursor += valid; index += 1
        require(source.read(1) == b'', 'extra trace block or trailing bytes')
    require(max_pcm <= 2.0 / 32768.0, 'trace/output PCM mismatch')
    require(max_sum <= 1e-10 and max_product <= 1e-10, 'trace composition/product mismatch')
    if not count:
        return np.concatenate(clean_parts), np.concatenate(noise_parts), max_pcm, clipped
    require(measured > 0 and np.all(powers > 0), 'empty or zero-power path')
    mean = powers / measured
    variance = np.maximum(0.0, squares / measured - mean * mean)
    case = {'delay_ms': geometry[0], 'spread_hz': geometry[1], 'samples': measured,
            'mean_power': mean.tolist(), 'power_split': (mean / mean.sum()).tolist(),
            'fading_cv': (np.sqrt(variance) / mean).tolist(),
            'trace_matches_audio': True, 'trace_products_match': True,
            'clipped_samples': clipped, 'clipped_fraction': clipped / total, 'maximum_pcm_error': max_pcm, 'maximum_sum_error': max_sum, 'maximum_product_error': max_product}
    case['passed'] = composition_pass(case)
    return case


def write_probe(path, seconds, tone=False):
    import numpy as np
    n = FS * seconds
    if tone:
        x = 0.25 * np.cos(2 * np.pi * 1500 * np.arange(n) / FS)
    else:
        rng = np.random.default_rng(1)
        spectrum = np.fft.rfft(rng.normal(0, 1, n)); f = np.fft.rfftfreq(n, 1 / FS)
        spectrum[(f < 300) | (f > 3000)] = 0
        x = np.fft.irfft(spectrum, n); x *= 0.25 / np.max(np.abs(x))
    with wave.open(str(path), 'wb') as stream:
        stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(FS)
        stream.writeframes((x * 32767).astype('<i2').tobytes())


def snr_measurement(clean, noise, offset):
    """One-sided Hann PSD, 1 s nonoverlapping segments; integrate 300..3300 Hz.

    No pass threshold is assigned: this reports the present instrument's result,
    including the residual under the caller's unchanged campaign offset.
    """
    import numpy as np
    n = FS; segments = len(noise) // n
    require(segments > 0, 'SNR probe too short')
    frames = noise[:segments*n].reshape(segments, n); window = np.hanning(n)
    psd = np.abs(np.fft.rfft(frames * window, axis=1)) ** 2 / (FS * (window*window).sum())
    psd[:, 1:-1] *= 2
    # 3000 one-Hz bins; half-open upper edge avoids double-counting a bandwidth bin.
    noise_power = float(psd[:, 300:3300].sum(axis=1).mean())
    signal_power = float(np.mean(clean*clean))
    require(signal_power > 0 and noise_power > 0, 'invalid SNR probe power')
    delivered = 10 * math.log10(signal_power / noise_power)
    return {'scope': 'pre-PCM trace signal/noise; informational, not post-clipping audio quality or calibration', 'commanded_db': 7.0,
            'measured_db_300_to_3300_hz': delivered, 'measured_delivery_offset_db': delivered - 7.0,
            'campaign_offset_db': offset, 'residual_with_campaign_offset_db': delivered - 7.0 + offset,
            'segments': segments, 'signal_power': signal_power, 'noise_power_3000_hz': noise_power}


def run_probe(executable, directory, seconds, geometry=None):
    source, output, trace = (directory / name for name in ('input.wav', 'output.wav', 'truth.bin'))
    write_probe(source, seconds, tone=geometry is None)
    flags = (['--direct'] if geometry is None else
             ['--spread', str(geometry[1]), '--delay2', str(geometry[0]), '--spread2', str(geometry[1])])
    command = [str(executable), *flags, '--snr', '7' if geometry is None else '60', '--seed', str(PROFILE['seed']),
               '--truth-out', str(trace), str(source), str(output)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    require(result.returncode == 0, 'PathSim failed: ' + (result.stdout + result.stderr)[-1000:])
    return inspect_trace(trace, output, seconds, geometry)


def qualify(executable, output, offset=-0.40):
    require(finite(offset), 'nonfinite campaign offset')
    executable = Path(executable).resolve(strict=True); output = Path(output)
    require(not output.exists(), 'report already exists; use a new output path')
    try:
        import numpy
    except ImportError as error:
        raise ValueError('NumPy is required for measurement; install the documented qualifier dependencies') from error
    before = sha256(executable)
    cases = []
    for geometry in PROFILE['geometries']:
        with tempfile.TemporaryDirectory(prefix='pathsim-composition-') as folder:
            case = run_probe(executable, Path(folder), PROFILE['seconds'], geometry)
        cases.append(case)
        print(json.dumps(case), flush=True)
    with tempfile.TemporaryDirectory(prefix='pathsim-snr-') as folder:
        clean, noise, error, clipped = run_probe(executable, Path(folder), 60)
    snr = snr_measurement(clean, noise, offset); snr['maximum_pcm_error'] = error
    snr['clipped_samples'] = clipped; snr['clipped_fraction'] = clipped / (60 * FS)
    require(sha256(executable) == before, 'executable changed during qualification')
    report = {'schema': SCHEMA, 'profile': PROFILE,
              'producer': {'python': platform.python_version(), 'platform': platform.platform(), 'script_sha256': sha256(__file__), 'numpy': numpy.__version__},
              'instrument': {'name': executable.name, 'sha256': before},
              'composition': {'cases': cases, 'passed': all(case['passed'] for case in cases)},
              'snr_measurement': snr}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    return 0 if report['composition']['passed'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pathsim', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--snr-offset', type=float, default=-0.40,
                        help='unchanged campaign convention; informational residual only')
    args = parser.parse_args()
    try:
        return qualify(args.pathsim, args.out, args.snr_offset)
    except (OSError, ValueError, KeyError, struct.error, subprocess.SubprocessError) as error:
        print('Qualification failed: ' + str(error))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
