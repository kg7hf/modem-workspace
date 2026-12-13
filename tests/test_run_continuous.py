# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""The local hour-run adapter preserves verification, command and scoring boundaries."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools/ci'))
import run_continuous as runner


class LocalDwellTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.inputs = self.root / 'inputs'; self.inputs.mkdir()
        (self.inputs / 'payload.bin').write_bytes(b'payload')
        self.decoder = self.root / 'decoder'; self.decoder.write_bytes(b'fake decoder identity')
        self.out = self.root / 'run'
        self.row = {'files': {'payload.bin': {'bytes': 7}}}
        self.data = {'cases': {'600L': self.row}, 'adaptive_max_bad_frames': 95}
        self.argv = ['--decoder', str(self.decoder), '--inputs', str(self.inputs), '--case', '600L:adaptive', '--out', str(self.out)]

    def test_command_uses_whole_payload_and_original_loss_of_lock_limit(self):
        self.assertEqual(runner.command(self.decoder, self.inputs, self.row, 'adaptive'),
                         [str(self.decoder), str(self.inputs / 'capture.wav'), '--expect-file', str(self.inputs / 'payload.bin'),
                          '--single-burst', '--engine', 'adaptive', '--maximum-payload-octets', '4103', '--loss-of-lock-frames', '1000000'])

    def test_verified_inputs_precede_execute_and_original_scorer_receives_measurement(self):
        events = []
        def verify(*args): events.append('verify')
        def execute(*args): events.append('execute'); return 0, 200.0, 3.0
        parsed = {'status': 'passed', 'mode': '600L', 'engine': 'adaptive'}
        with patch.object(runner.dwell, 'catalog', return_value=self.data), patch.object(runner.dwell, 'verify_inputs', side_effect=verify), patch.object(runner.dwell, 'execute', side_effect=execute), patch.object(runner.dwell, 'parse_log', return_value=parsed) as scoring:
            self.assertEqual(runner.main(self.argv), 0)
        self.assertEqual(events, ['verify', 'execute'])
        self.assertEqual(scoring.call_args.args[1:], (b'payload', self.row, 'adaptive', 0, 200.0, 95))
        saved = json.loads((self.out / 'combined.json').read_text())
        self.assertEqual(saved['continuous_selected'], ['600L:adaptive'])
        self.assertEqual(saved['continuous']['results'][0]['status'], 'passed')
        self.assertEqual(saved['core_sha'], '')  # never invent an installed source revision

    def test_bad_input_does_not_create_output_or_launch_decoder(self):
        with patch.object(runner.dwell, 'catalog', return_value=self.data), patch.object(runner.dwell, 'verify_inputs', side_effect=ValueError('changed continuous input')), patch.object(runner.dwell, 'execute') as execute:
            self.assertEqual(runner.main(self.argv), 2)
        execute.assert_not_called(); self.assertFalse(self.out.exists())

    def test_output_inside_inputs_is_refused_without_altering_the_package(self):
        with patch.object(runner.dwell, 'catalog', return_value=self.data), patch.object(runner.dwell, 'verify_inputs') as verify, patch.object(runner.dwell, 'execute') as execute:
            self.assertEqual(runner.main([*self.argv, '--out', str(self.inputs / 'results')]), 2)
        verify.assert_not_called(); execute.assert_not_called()
        self.assertEqual(sorted(p.name for p in self.inputs.iterdir()), ['payload.bin'])

    def test_timeout_remains_setup_error_with_a_saved_result(self):
        with patch.object(runner.dwell, 'catalog', return_value=self.data), patch.object(runner.dwell, 'verify_inputs'), patch.object(runner.dwell, 'execute', side_effect=TimeoutError('decoder timed out')):
            self.assertEqual(runner.main(self.argv), 2)
        result = json.loads((self.out / 'result.json').read_text())
        self.assertEqual(result['status'], 'setup-error'); self.assertIn('timed out', result['error'])

    def test_cli_rejects_invalid_selection_before_running_anything(self):
        completed = subprocess.run([sys.executable, '-B', str(ROOT / 'tools/ci/run_continuous.py'), *self.argv, '--case', '75L:siso'], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 2); self.assertIn('continuous must', completed.stderr)
        self.assertFalse(self.out.exists())

if __name__ == '__main__':
    unittest.main()
