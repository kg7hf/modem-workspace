#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Arrival-phase variants of a stored render: the same capture with 0..N-1 extra samples of lead in front.

A burst's preamble reaches the receiver at some phase of the symbol clock (20 samples per symbol at 48 kHz for the serial tone), and acquisition can pick a different boundary at different phases.
This writes one variant per lead length: the lead is the first samples of the render itself (its opening noise, before the preamble), so the level does not step and nothing else changes.
It writes the variants and a new hash-pinned file-smoke spec that names them (no mock cut).

usage: make_lead_variants.py --base-spec gap-specs/gap-smoke-600S-nocut-100.json --case S60064 --leads 0-19 --out-dir DIR --spec-out gap-specs/gap-smoke-lead-S60064.json
Both specs are retired: their cards are the terminal's Catch2 system tests (modem-terminal tests/system/data/nocut-600S-100.csv and lead-S60064.csv). The base spec is recoverable with
`git show 29ec840:tests/campaign/gap-specs/gap-smoke-600S-nocut-100.json`; the variants are deterministic, so the manifest's hashes check the result.
Environment: CAMPAIGN_INPUTS (the stored renders; DIR must be a new folder inside it).
Exit: 0 written, 2 setup error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import inputs, wavio  # noqa: E402

RATE = 48000


def parse_leads(text: str) -> list[int]:
    first, _, last = text.partition("-")
    try:
        leads = list(range(int(first), int(last or first) + 1))
    except ValueError:
        raise inputs.InputError(f"--leads {text!r} is not a range of non-negative sample counts") from None
    if not leads or min(leads) < 0:
        raise inputs.InputError(f"--leads {text!r} is not a range of non-negative sample counts")
    return leads


def with_lead(samples: list[int], lead: int) -> list[int]:
    """The render preceded by its own first `lead` samples (its opening noise)."""
    if lead > len(samples):
        raise inputs.InputError("the lead is longer than the render")
    return samples[:lead] + samples


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-spec", type=Path, required=True)
    parser.add_argument("--case", required=True, help="case id in the base spec")
    parser.add_argument("--leads", default="0-19", help="range of lead lengths in samples, for example 0-19")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--spec-out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        base = json.loads(args.base_spec.read_text(encoding="utf-8"))
        case = next((c for c in base["cases"] if c["id"] == args.case), None)
        if case is None:
            raise inputs.InputError(f"{args.case} is not in {args.base_spec}")
        base_dir = inputs.expand(base.get("inputs_dir", "$CAMPAIGN_INPUTS"))
        source = inputs.stored_input(base_dir, case["wav"], case.get("wav_sha256"), f"{args.case} render")
        rate, channels, width, samples = wavio.read_wav(source)
        if (rate, channels, width) != (RATE, 1, 2):
            raise inputs.InputError(f"{source}: expected 48 kHz mono PCM16")
        leads = parse_leads(args.leads)
        out_dir = args.out_dir.resolve()
        if out_dir.exists():
            raise inputs.InputError(f"{out_dir} exists; variants are never overwritten")
        try:
            relative_dir = out_dir.relative_to(Path(base_dir).resolve()).as_posix()
        except ValueError:
            raise inputs.InputError(f"{out_dir} must be inside the inputs directory {base_dir}") from None
        out_dir.mkdir(parents=True)
        cases = []
        for lead in leads:
            target = out_dir / f"{args.case}-lead{lead:02d}.wav"
            wavio.write_wav(target, RATE, with_lead(samples, lead), 2, 1)
            variant = {key: value for key, value in case.items() if key not in ("cut_at", "cut_frames", "report_frames")}
            variant.update(id=f"{args.case}-lead{lead:02d}", wav=f"{relative_dir}/{target.name}", wav_sha256=inputs.sha256_file(target), seconds=round((len(samples) + lead) / RATE, 3),
                           lead_samples=lead, source_wav=case["wav"], source_wav_sha256=case.get("wav_sha256"))
            cases.append(variant)
    except (inputs.InputError, OSError, KeyError, ValueError, wavio.WavError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    spec = dict(base, name=args.spec_out.stem, cases=cases,
                description=(f"{args.case} through the terminal file source with {leads[0]} to {leads[-1]} extra samples of lead (the render's own opening noise), no mock cut: the arrival-phase sweep "
                             f"of kg7hf/modem-core-full#46 (does the card decode exactly at the phases where acquisition is good?). Built by tests/campaign/make_lead_variants.py."),
               validation="engineering; arrival-phase sweep of core-full#46")
    args.spec_out.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(cases)} variants to {out_dir} and {args.spec_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
