#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Replay one verified retained hour locally; no fleet, network or board control."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import continuous_dwells as dwell


def command(decoder, inputs, row, engine):
    """Use the same receiver options as the maintained whole-hour campaign."""
    return [str(decoder), str(inputs / 'capture.wav'), '--expect-file', str(inputs / 'payload.bin'),
            '--single-burst', '--engine', engine, '--maximum-payload-octets',
            str(row['files']['payload.bin']['bytes'] + 4096), '--loss-of-lock-frames', '1000000']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--decoder', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True, help='installed directory containing capture.wav and payload.bin')
    parser.add_argument('--case', required=True, help='mode:engine, for example 600L:adaptive')
    parser.add_argument('--out', type=Path, required=True, help='new result directory')
    parser.add_argument('--timeout', type=int, default=21000)
    args = parser.parse_args(argv)
    result = {'schema': 'continuous-dwells.result/1', 'status': 'setup-error'}
    try:
        data = dwell.catalog()
        chosen = dwell.select(args.case, data['cases'])
        dwell.require(len(chosen) == 1, 'select exactly one mode:engine')
        dwell.require(args.timeout > 0, 'timeout must be positive')
        mode, engine = chosen[0].split(':'); row = data['cases'][mode]
        decoder, inputs, out = args.decoder.resolve(), args.inputs.resolve(), args.out.resolve()
        dwell.require(decoder.is_file(), 'decoder executable is missing')
        dwell.require(not out.exists(), 'output must not exist')
        dwell.require(not inputs.is_relative_to(out) and not out.is_relative_to(inputs), 'output and inputs must be separate trees')
        dwell.verify_inputs(inputs, row)
        out.mkdir(parents=True, exist_ok=False)
        cmd = command(decoder, inputs, row, engine)
        required_mib, _ = dwell.requirements(chosen[0])
        dwell.save(out / 'invocation.json', {'command': cmd, 'required_memory_mib': required_mib, 'timeout_seconds': args.timeout})
        try:
            code, peak, seconds = dwell.execute(cmd, out / 'decode.log', args.timeout, required_mib, dict(os.environ))
            result = dwell.parse_log(out / 'decode.log', (inputs / 'payload.bin').read_bytes(), row, engine, code, peak, data['adaptive_max_bad_frames'])
            result.update(wall_seconds=seconds, decoder_sha256=dwell.sha(decoder), catalog_sha256=dwell.sha(dwell.CATALOG), input_files=row['files'])
            report = {'schema': 'distributed-battery.report/1', 'status': result['status'], 'core_sha': '',
                      'continuous_selected': chosen, 'continuous': {'results': [result]}, 'problems': []}
            dwell.save(out / 'combined.json', report)
            return 0 if result['status'] == 'passed' else 1
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, TimeoutError) as error:
            result['error'] = str(error)
            return 2
        finally:
            dwell.save(out / 'result.json', result)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('continuous replay: ' + str(error), file=sys.stderr)
        return 2

if __name__ == '__main__':
    raise SystemExit(main())
