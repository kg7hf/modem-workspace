#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Explicit NumPy numerical checks; run alongside the stdlib report tests."""
from pathlib import Path
import math
import struct
import tempfile
import unittest
import wave
try:
    import numpy as np
except ImportError:
    raise SystemExit('Install NumPy to run the documented numerical qualifier checks; nothing was tested.')
import qualify_pathsim as q


class NumericalTests(unittest.TestCase):
    def fixture(self, root, second_power=1.0, static=False, corrupt=False, clip=False):
        frames = 3 * q.FS
        blocks = math.ceil(frames / 2048); total = blocks * 2048
        rng = np.random.default_rng(3)
        power = rng.exponential(0.5, (total, 2)); power[:, 1] *= second_power
        if static: power[:, 1] = 0.5
        tap = np.sqrt(power).astype(complex)
        xp = np.full_like(tap, 0.1 if not clip else 2.0)
        hx = tap * xp; y = hx.real.sum(axis=1)
        values = np.zeros((total, 14))
        values[:, 0:4:2] = xp.real; values[:, 1:4:2] = xp.imag
        values[:, 4:8:2] = hx.real; values[:, 5:8:2] = hx.imag
        values[:, 8:12:2] = tap.real; values[:, 9:12:2] = tap.imag
        values[:, -1] = y
        truth = root / 'trace.bin'; wav = root / 'out.wav'
        with truth.open('wb') as stream:
            stream.write(b'M110PTr1' + struct.pack('<iiiIdidi', 1, q.FS, 2048, 4242, 60.0, 1, 0.122, 2))
            for path in [(0.0, 0, 1.0, 0.0), (2.0, 16, 1.0, 0.0)]: stream.write(struct.pack('<didd', *path))
            for index in range(blocks):
                stream.write(struct.pack('<iid', index, 2048, 1.0))
                stream.write(values[index*2048:(index+1)*2048].astype('<f8').tobytes())
        pcm = np.trunc(np.clip(y[:frames], -1, 1) * 32767).astype('<i2')
        if corrupt: pcm[16001] += 100
        with wave.open(str(wav), 'wb') as stream:
            stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(q.FS); stream.writeframes(pcm.tobytes())
        return truth, wav

    def test_truth_padding_pcm_and_power_statistics(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = self.fixture(Path(folder))
            result = q.inspect_trace(*paths, 3, [2.0, 1.0])
            self.assertEqual(result['samples'], q.FS)
            self.assertTrue(result['passed']); self.assertEqual(result['maximum_pcm_error'], 0)
            self.assertTrue(all(abs(v - 1) < 0.05 for v in result['fading_cv']))

    def test_static_and_unequal_true_audio_fail_without_normalizing_taps(self):
        with tempfile.TemporaryDirectory() as folder:
            for options in ({'static': True}, {'second_power': 0.5}):
                paths = self.fixture(Path(folder), **options)
                self.assertFalse(q.inspect_trace(*paths, 3, [2.0, 1.0])['passed'])

    def test_audio_mismatch_and_truncated_trace_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = self.fixture(Path(folder), corrupt=True)
            with self.assertRaisesRegex(ValueError, 'PCM mismatch'): q.inspect_trace(*paths, 3, [2.0, 1.0])
            paths = self.fixture(Path(folder)); paths[0].write_bytes(paths[0].read_bytes()[:-1])
            with self.assertRaisesRegex(ValueError, 'truncated'): q.inspect_trace(*paths, 3, [2.0, 1.0])

    def test_clipping_is_recorded_and_pcm_clamp_is_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            result = q.inspect_trace(*self.fixture(Path(folder), clip=True), 3, [2.0, 1.0])
            self.assertGreater(result['clipped_samples'], 0)
            self.assertEqual(result['maximum_pcm_error'], 0)

    def test_snr_estimator_known_white_noise_bandwidth(self):
        n = 58 * q.FS; t = np.arange(n)
        clean = 0.25 * np.cos(2*np.pi*1500*t/q.FS)
        noise = np.random.default_rng(2).normal(0, 0.05, n)
        result = q.snr_measurement(clean, noise, -0.4)
        expected = 10*math.log10((0.25**2/2)/(0.05**2*3000/4000))
        self.assertAlmostEqual(result['measured_db_300_to_3300_hz'], expected, delta=0.1)
        self.assertEqual(result['segments'], 58)
        self.assertAlmostEqual(result['residual_with_campaign_offset_db'],
                               result['measured_delivery_offset_db'] - 0.4)


if __name__ == '__main__':
    unittest.main()
