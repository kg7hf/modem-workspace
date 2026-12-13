#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""A back-to-back burst train (kg7hf/modem-core-full#114): N renders of one mode with a gap of
silence and a noise floor between them, as one 48 kHz mono pcm16 WAV, plus a manifest of where
each burst starts and the message each carries. The live tool's --cut inside one burst makes
the broken burst the #114 gate needs: every burst after it must still be acquired.

usage: make_burst_train.py <m110_tx_to_pcm> <rate> <short|long> <count> <gap_seconds> <noise_dbfs> <out.wav> [--seed N] [--octets N]
The bursts carry printable ASCII messages (the renderer's message form; its --file form is not
used) of --octets characters (default 40 + 7 i), written beside the WAV as <stem>_burst<i>.bin.
"""
from __future__ import annotations

import argparse
import json
import random
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

SAMPLE_RATE = 48000


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tx")
    ap.add_argument("rate")
    ap.add_argument("interleave", choices=["short", "long"])
    ap.add_argument("count", type=int)
    ap.add_argument("gap_seconds", type=float)
    ap.add_argument("noise_dbfs", type=float)
    ap.add_argument("out")
    ap.add_argument("--seed", type=int, default=114)
    ap.add_argument("--octets", type=int, default=0, help="message length; 0 = 40 + 7 i")
    a = ap.parse_args()

    gap = int(a.gap_seconds * SAMPLE_RATE)
    noise_rms = 32768.0 * 10 ** (a.noise_dbfs / 20.0) if a.noise_dbfs > -200 else 0.0
    rng = random.Random(a.seed)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    manifest = []
    samples: list[int] = []
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(a.count):
            length = a.octets if a.octets > 0 else 40 + 7 * i
            message = "".join(chr(0x21 + rng.randrange(94)) for _ in range(length))
            pcm = Path(tmp) / f"b{i}.pcm"
            r = subprocess.run([a.tx, "--bits", "16", a.rate, a.interleave, str(pcm), message], capture_output=True, text=True, check=False)
            if r.returncode != 0:
                print(f"m110_tx_to_pcm failed: {r.stderr.strip()[:200]}", file=sys.stderr)
                return 2
            burst = pcm.read_bytes()
            n = len(burst) // 2
            (out.parent / f"{out.stem}_burst{i}.bin").write_bytes(message.encode("ascii"))
            manifest.append({"burst": i, "start_frame": len(samples) + gap, "frames": n, "payload_file": f"{out.stem}_burst{i}.bin", "octets": length})
            samples.extend([0] * gap)
            samples.extend(struct.unpack(f"<{n}h", burst))
    samples.extend([0] * gap)
    if noise_rms > 0:
        samples = [max(-32768, min(32767, int(round(s + rng.gauss(0.0, noise_rms))))) for s in samples]
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    out.with_suffix(".manifest.json").write_text(
        json.dumps({"rate": a.rate, "interleave": a.interleave, "gap_frames": gap, "noise_dbfs": a.noise_dbfs, "seed": a.seed, "bursts": manifest}, indent=1), encoding="utf-8")
    print(f"wrote {out}: {a.count} bursts, {len(samples)} frames ({len(samples) / SAMPLE_RATE:.1f} s)")
    for m in manifest:
        print(f"  burst {m['burst']}: start {m['start_frame']} ({m['start_frame'] / SAMPLE_RATE:.2f} s), {m['frames']} frames, {m['octets']} octets")
    return 0


if __name__ == "__main__":
    sys.exit(main())
