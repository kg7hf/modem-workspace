#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Exercise real offline ALE tools without opening any audio or radio device."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).parent / 'campaign/tools/ale'))
import ale_2g_pathsim_campaign as words
import ale_2g_link_pathsim_campaign as links


def main():
    tx, rx, link = sys.argv[1:]
    def run(*args):
        return subprocess.run(args, capture_output=True, text=True, timeout=30)
    dump = run(tx, 'sound', 'KG7HF', '8', '0', '--dump')
    assert dump.returncode == 0, dump.stderr
    expected = [int(x, 16) for x in re.search(r'^words:(.*)$', dump.stdout, re.M).group(1).split()]
    symbols = [int(x) for x in re.search(r'^symbols:(.*)$', dump.stdout, re.M).group(1).split()]
    assert expected and symbols
    with tempfile.TemporaryDirectory() as directory:
        raw = str(Path(directory) / 'sound.raw')
        words.write_raw(raw, words.upsample_to_48k(words.render_8k(symbols, 0.7, 20), 8000))
        for engine in ('hard', 'soft'):
            result = run(rx, raw, '48000', '3', engine)
            assert result.returncode == 0, result.stderr
            received = [int(x, 16) for x in re.findall(r'word=0x([0-9a-fA-F]+)', result.stdout)]
            recovered, spurious = words.score_trial(expected, received)
            assert recovered == len(expected) and spurious == 0, (engine, recovered, len(expected), spurious)
        frames = links.dump_frames(link, 'ALPHA', 'BRAVO', dict(os.environ))
        assert set(frames) == {'call', 'response', 'ack'} and all(frames.values())
    # The name is retained for compatibility, but this package cannot output audio.
    attempted = run(tx, 'sound', 'KG7HF', '8', '0', 'CABLE')
    assert attempted.returncode != 0 and 'native audio backend was not available at configure time' in attempted.stderr, attempted.stderr
    print('ALE hard/soft recovery, handshake dumps and unavailable audio passed')

if __name__ == '__main__':
    main()
