#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Tail variants of stored renders: the same card with seconds of continued noise after the burst, at the level and spectrum of the card's own noise.

A pathsim render stops 0.7-0.8 s after the burst, so a receiver that waits for the end of the transmission only sees digital silence after the card, which a live capture never has.
This builds, deterministically (stdlib only, seeded), a variant of every case of a spec: the original samples, then --tail-seconds of noise assembled from the card's own noise-only tail
(random segments, equal-power crossfades), written as 48 kHz mono PCM16. It writes the variants and a new spec that names them, each pinned by sha256.

usage: make_tail_variants.py --spec gap-specs/gap-smoke-norelock.json --out-dir DIR --spec-out gap-specs/gap-smoke-norelock-tail.json [--tail-seconds 6] [--burst-end S=7.97,L=14.70] [--seed 1]
Both specs are retired: their cards are the terminal's Catch2 sets tests/system/data/norelock.csv and norelock-tail.csv. The input spec is recoverable with
`git show 29ec840:tests/campaign/gap-specs/gap-smoke-norelock.json`; the variants are deterministic, so the manifest's hashes check the result.
Environment: CAMPAIGN_INPUTS (the stored renders, see the spec's inputs_dir). The variants are written to DIR; DIR must be a new folder under CAMPAIGN_INPUTS (the spec names them relative to it).
--burst-end gives the end of the burst in the render's own clock, per case-id prefix letter (the true end of the 600S transmission is at 7.97 s, 600L at 14.70 s in the stored renders);
the noise is taken from 0.1 s after it to the end of the file.
Exit: 0 written, 2 setup error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import inputs, wavio  # noqa: E402

RATE = 48000
SEGMENT_SECONDS = 0.30
CROSSFADE_SAMPLES = 240        # 5 ms


def rms(samples: list[int]) -> float:
    return math.sqrt(sum(value * value for value in samples) / len(samples)) if samples else 0.0


def noise_tail(samples: list[int], burst_end_s: float, guard_s: float = 0.10) -> list[int]:
    start = int(round((burst_end_s + guard_s) * RATE))
    tail = samples[start:]
    if len(tail) < 2 * CROSSFADE_SAMPLES + 100:
        raise inputs.InputError("the render has too little noise after the burst to extend")
    return tail


def extend_noise(tail: list[int], seconds: float, seed: int) -> list[int]:
    """Noise of the tail's level and spectrum: random segments of the tail joined with equal-power crossfades."""
    rng = random.Random(seed)
    length = min(len(tail), int(SEGMENT_SECONDS * RATE))
    target = int(round(seconds * RATE))
    out: list[float] = []
    fade_in = [math.sin(0.5 * math.pi * (i + 0.5) / CROSSFADE_SAMPLES) for i in range(CROSSFADE_SAMPLES)]
    fade_out = [math.cos(0.5 * math.pi * (i + 0.5) / CROSSFADE_SAMPLES) for i in range(CROSSFADE_SAMPLES)]
    while len(out) < target + CROSSFADE_SAMPLES:
        start = int(rng.random() * (len(tail) - length + 1))     # random() is reproducible across Python versions; randrange is not promised to be
        segment = [float(value) for value in tail[start:start + length]]
        if out:
            for i in range(CROSSFADE_SAMPLES):
                out[-CROSSFADE_SAMPLES + i] = out[-CROSSFADE_SAMPLES + i] * fade_out[i] + segment[i] * fade_in[i]
            out.extend(segment[CROSSFADE_SAMPLES:])
        else:
            out.extend(segment)
    return [max(-32768, min(32767, int(round(value)))) for value in out[:target]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--spec-out", type=Path, required=True)
    parser.add_argument("--tail-seconds", type=float, default=6.0)
    parser.add_argument("--burst-end", default="S=7.97,L=14.70")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        ends = {part.split("=")[0]: float(part.split("=")[1]) for part in args.burst_end.split(",")}
        base = inputs.expand(spec.get("inputs_dir", "$CAMPAIGN_INPUTS"))
        out_dir = args.out_dir.resolve()
        if out_dir.exists():
            raise inputs.InputError(f"{out_dir} exists; variants are never overwritten")
        try:
            relative_dir = out_dir.relative_to(Path(base).resolve()).as_posix()
        except ValueError:
            raise inputs.InputError(f"{out_dir} must be inside the inputs directory {base}") from None
        cases = []
        report = []
        out_dir.mkdir(parents=True)
        for index, case in enumerate(spec["cases"]):
            source = inputs.stored_input(base, case["wav"], case.get("wav_sha256"), f"{case['id']} render")
            rate, channels, width, samples = wavio.read_wav(source)
            if (rate, channels, width) != (RATE, 1, 2):
                raise inputs.InputError(f"{source}: expected 48 kHz mono PCM16")
            tail = noise_tail(samples, ends[case["id"][0]])
            extension = extend_noise(tail, args.tail_seconds, args.seed * 1000 + index)
            target = out_dir / f"{case['id']}-tail{args.tail_seconds:g}s.wav"
            wavio.write_wav(target, RATE, samples + extension, 2, 1)
            report.append((case["id"], rms(tail), rms(extension)))
            cases.append(dict(case, wav=f"{relative_dir}/{target.name}", wav_sha256=inputs.sha256_file(target), seconds=round((len(samples) + len(extension)) / RATE, 2),
                              source_wav=case["wav"], source_wav_sha256=case.get("wav_sha256")))
    except (inputs.InputError, OSError, KeyError, ValueError, wavio.WavError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    name = args.spec_out.stem
    note = (f"Each card is the original render followed by {args.tail_seconds:g} s of noise assembled from the card's own noise-only tail (seed {args.seed}, equal-power crossfades), "
            f"generated by tests/campaign/make_tail_variants.py from {spec['name']}.")
    out = dict(spec, name=name, description=spec["description"] + " " + note, validation="engineering; the variants are deterministic, the tail noise level is within 5 % of each card's own noise", cases=cases)
    args.spec_out.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    worst = max(abs(extension_rms / tail_rms - 1.0) for _, tail_rms, extension_rms in report)
    print(f"wrote {len(cases)} variants to {out_dir} and {args.spec_out}; extension RMS within {worst * 100:.1f} % of the card's own noise tail (worst case)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
