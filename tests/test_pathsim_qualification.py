# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Composition report guards need no NumPy, simulator, audio device or network."""
import copy
import contextlib
import importlib.util
import io
import math
from pathlib import Path
import struct
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tests/campaign/tools/ale'
sys.path.insert(0, str(TOOLS))
import qualify_pathsim as q
import ale_2g_pathsim_campaign as campaign


def report(executable):
    cases = []
    for delay, spread in q.PROFILE['geometries']:
        cases.append(dict(delay_ms=delay, spread_hz=spread, samples=4784000, passed=True,
                          power_split=[0.5, 0.5], fading_cv=[1.0, 1.0], trace_matches_audio=True,
                          trace_products_match=True, clipped_samples=0, maximum_pcm_error=0.0,
                          maximum_sum_error=0.0, maximum_product_error=0.0))
    return {'schema': q.SCHEMA, 'profile': copy.deepcopy(q.PROFILE),
            'instrument': {'sha256': q.sha256(executable)}, 'composition': {'cases': cases, 'passed': True},
            'snr_measurement': dict(commanded_db=7.0, segments=58, campaign_offset_db=-0.4,
                                   measured_db_300_to_3300_hz=7.4, measured_delivery_offset_db=0.4,
                                   residual_with_campaign_offset_db=0.0, signal_power=1.0,
                                   noise_power_3000_hz=0.2, maximum_pcm_error=0.0, clipped_samples=0)}


class QualificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.exe = Path(self.temp.name) / 'instrument'; self.exe.write_bytes(b'test executable identity')
        self.value = report(self.exe)

    def test_current_report_binds_executable_and_profile(self):
        self.assertIn('composition only', q.validate_report(self.value, self.exe)['scope'])
        self.exe.write_bytes(b'changed')
        with self.assertRaises(ValueError): q.validate_report(self.value, self.exe)

    def test_fixed_seed_duration_and_stimulus_cannot_be_changed(self):
        for key, value in [('seed', 7), ('seconds', 60), ('stimulus', {})]:
            candidate = copy.deepcopy(self.value); candidate['profile'][key] = value
            with self.assertRaises(ValueError): q.validate_report(candidate, self.exe)

    def test_static_path_and_unequal_path_power_refuse(self):
        for field, value in [('fading_cv', [1.0, 0.0]), ('power_split', [2/3, 1/3]),
                             ('power_split', [0.5, 0.49])]:
            candidate = copy.deepcopy(self.value); candidate['composition']['cases'][0][field] = value
            with self.assertRaises(ValueError): q.validate_report(candidate, self.exe)

    def test_original_threshold_boundaries_are_not_relaxed(self):
        self.assertFalse(q.composition_pass({'power_split': [0.48, 0.52], 'fading_cv': [1, 1]}))
        self.assertFalse(q.composition_pass({'power_split': [0.5, 0.5], 'fading_cv': [0.5, 1]}))

    def test_nonfinite_bool_and_wrong_length_values_refuse(self):
        for value in ([math.nan, 1], [math.inf, 1], [True, 1], [1]):
            candidate = copy.deepcopy(self.value); candidate['composition']['cases'][0]['fading_cv'] = value
            with self.assertRaises(ValueError): q.validate_report(candidate, self.exe)

    def test_failure_missing_geometry_or_trace_mismatch_refuses(self):
        for field, value in [('passed', False), ('trace_matches_audio', False), ('trace_products_match', False),
                             ('samples', 1), ('maximum_pcm_error', 0.1)]:
            candidate = copy.deepcopy(self.value); candidate['composition']['cases'][0][field] = value
            with self.assertRaises(ValueError): q.validate_report(candidate, self.exe)
        self.value['composition']['cases'].pop()
        with self.assertRaises(ValueError): q.validate_report(self.value, self.exe)

    def test_snr_is_informational_but_cannot_be_stale_or_nonfinite(self):
        self.value['snr_measurement'].update(measured_db_300_to_3300_hz=17.0,
            measured_delivery_offset_db=10.0, residual_with_campaign_offset_db=9.6)
        q.validate_report(self.value, self.exe)  # No invented SNR pass tolerance.
        with self.assertRaises(ValueError): q.validate_report(self.value, self.exe, 0.0)
        self.value['snr_measurement']['signal_power'] = math.nan
        with self.assertRaises(ValueError): q.validate_report(self.value, self.exe)

    def test_consumer_refuses_legacy_or_missing_report_without_starting_tools(self):
        import json
        path = Path(self.temp.name) / 'legacy.json'
        path.write_text(json.dumps({'composition': {'power_split': [0.5, 0.5], 'fading_cv': [1, 1]}}))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(campaign.check_qualification(str(path), str(self.exe)), (None, 2))
            self.assertEqual(campaign.check_qualification(str(path) + '.missing', str(self.exe)), (None, 2))

    def test_documented_isolated_help_works_for_both_consumers(self):
        import subprocess
        for name in ('ale_2g_pathsim_campaign.py', 'ale_2g_link_pathsim_campaign.py'):
            result = subprocess.run([sys.executable, '-I', '-B', str(TOOLS / name), '--help'],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('--qualification', result.stdout)

    def test_header_refuses_wrong_version_nonfinite_and_truncation(self):
        for data in (b'bad', b'M110PTr1' + b'\0'*40):
            with self.assertRaises(ValueError): q.trace_header(io.BytesIO(data))


if __name__ == '__main__':
    unittest.main()
