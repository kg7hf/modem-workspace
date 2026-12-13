#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Two-burst captures: burst A, line noise, burst B, for the next-burst scenario of the capture-gap repair (a repair that finishes after the next burst has begun).

A is a stored render that needs a repair (a no-relock card once the mock capture cut is applied), B a stored render that decodes exactly on its own. The capture is A's whole render, then noise
assembled from A's own noise tail (the level and spectrum of the channel), then B's whole render. The gap is counted from A's true end to B's preamble, so the noise inserted is the requested gap
minus the tail A already carries. One capture is written per gap, hash-pinned in a new file-smoke spec whose cases name both messages (messages: [A, B], each with its own reference payload)
and apply the mock cut inside A.

usage: make_next_burst_cards.py --base-spec gap-specs/gap-smoke-600S-nocut-100.json --a S60013 --b S60001 --gaps 1,10,90 --out-dir DIR --spec-out gap-specs/gap-smoke-next-burst.json
(The base spec is retired, its cards are the terminal's Catch2 set tests/system/data/nocut-600S-100.csv; recover it with `git show 29ec840:tests/campaign/gap-specs/gap-smoke-600S-nocut-100.json`.)
           [--a-end 7.97] [--cut-at 215040 --cut-frames 3100 --report-frames 192] [--seed 1]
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

import make_tail_variants as tail  # noqa: E402
from lib import inputs, wavio  # noqa: E402

RATE = tail.RATE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-spec", type=Path, required=True)
    parser.add_argument("--a", required=True, help="case id of burst A in the base spec")
    parser.add_argument("--b", required=True, help="case id of burst B in the base spec")
    parser.add_argument("--gaps", default="1,10,90", help="seconds from A's true end to B's preamble, comma separated")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--spec-out", type=Path, required=True)
    parser.add_argument("--a-end", type=float, default=7.97, help="end of A's burst in its own render, seconds")
    parser.add_argument("--cut-at", type=int, default=215040)
    parser.add_argument("--cut-frames", type=int, default=3100)
    parser.add_argument("--report-frames", type=int, default=192)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        base = json.loads(args.base_spec.read_text(encoding="utf-8"))
        by_id = {case["id"]: case for case in base["cases"]}
        base_dir = inputs.expand(base.get("inputs_dir", "$CAMPAIGN_INPUTS"))
        source = {}
        for key, card in (("A", args.a), ("B", args.b)):
            case = by_id[card]
            path = inputs.stored_input(base_dir, case["wav"], case.get("wav_sha256"), f"{card} render")
            rate, channels, width, samples = wavio.read_wav(path)
            if (rate, channels, width) != (RATE, 1, 2):
                raise inputs.InputError(f"{path}: expected 48 kHz mono PCM16")
            source[key] = (case, samples)
        out_dir = args.out_dir.resolve()
        if out_dir.exists():
            raise inputs.InputError(f"{out_dir} exists; captures are never overwritten")
        try:
            relative_dir = out_dir.relative_to(Path(base_dir).resolve()).as_posix()
        except ValueError:
            raise inputs.InputError(f"{out_dir} must be inside the inputs directory {base_dir}") from None
        payload = base["payload"]
        a_case, a_samples = source["A"]
        b_case, b_samples = source["B"]
        a_tail_seconds = len(a_samples) / RATE - args.a_end
        noise_source = tail.noise_tail(a_samples, args.a_end)
        gaps = [float(part) for part in args.gaps.split(",")]
        for gap in gaps:
            if gap - a_tail_seconds < 0:
                raise inputs.InputError(f"a gap of {gap:g} s is shorter than the {a_tail_seconds:.2f} s of noise burst A already carries after its end")
        out_dir.mkdir(parents=True)
        cases = []
        for index, gap in enumerate(gaps):
            insert = gap - a_tail_seconds
            samples = a_samples + tail.extend_noise(noise_source, insert, args.seed * 100 + index) + b_samples
            card_id = f"next-{args.a}-{args.b}-gap{gap:g}s"
            target = out_dir / f"{card_id}.wav"
            wavio.write_wav(target, RATE, samples, 2, 1)
            cases.append({"id": card_id, "wav": f"{relative_dir}/{target.name}", "wav_sha256": inputs.sha256_file(target), "rate": a_case["rate"], "seconds": round(len(samples) / RATE, 2),
                          "cut_at": args.cut_at, "cut_frames": args.cut_frames, "report_frames": args.report_frames, "gap_seconds": gap,
                          "messages": [{"id": "A", "card": args.a, "payload": payload}, {"id": "B", "card": args.b, "payload": payload}]})
    except (inputs.InputError, OSError, KeyError, ValueError, wavio.WavError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    spec = dict(base, name=args.spec_out.stem, cases=cases,
                description=(f"Two bursts in one capture: {args.a} (cut inside it by the mock capture, so its live receiver does not relock and a repair is needed), noise from its own tail, then {args.b} "
                             f"(clean, decodes exactly on its own). Gaps from A's end to B's preamble: {args.gaps} s. Scored per message (DCD to NO DCD) against each message's own reference. "
                             f"Built by tests/campaign/make_next_burst_cards.py (seed {args.seed})."),
                validation="engineering; scenario of the core#42 review (a repair that finishes after the next burst began)")
    spec.pop("payload", None)
    args.spec_out.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(cases)} captures to {out_dir} and {args.spec_out}: " + ", ".join(f"{case['id']} ({case['seconds']} s)" for case in cases))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
