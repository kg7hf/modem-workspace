#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Builds a trust reference (campaign.trustref/1) from a summary.json that the reference toolchain wrote (for example the Windows snapshot tools run on smoke-offline.json).

usage: make_trust_reference.py --summary runs/smoke-1/summary.json --out specs/trust-reference.json [--per-cell 4] [--golden 3]
Per cell it takes the first non-exact bursts (so bit-error equality is exercised) and then exact ones by seed, up to --per-cell; the first exact burst of each of the first --golden cells is
marked golden (the render hash of these is the channel check the SME asked for). The reference records which tools made it (sha256), so a refresh is visible in review.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def build(summary: dict, per_cell: int, golden: int) -> dict:
    if summary.get("schema") != "campaign.summary/1":
        raise ValueError("not a campaign.summary/1 file")
    by_cell: dict[str, list[dict]] = {}
    for burst in summary["bursts"]:
        by_cell.setdefault(burst["cell"], []).append(burst)
    picked = []
    golden_cells = list(by_cell)[:golden]
    for cell, items in by_cell.items():
        decoders = sorted({b["decoder"] for b in items})
        seeds = sorted({b["seed"] for b in items})
        outcome = {(b["seed"], b["decoder"]): b for b in items}
        misses = [s for s in seeds if any(not outcome[(s, d)]["exact"] for d in decoders)]
        hits = [s for s in seeds if s not in misses]
        chosen = (misses[:per_cell] + hits)[:per_cell]
        chosen_hits = [s for s in chosen if s in hits]
        first_hit = min(chosen_hits) if chosen_hits else None
        for seed in sorted(chosen):
            first = outcome[(seed, decoders[0])]
            picked.append({"cell": cell, "seed": seed, "golden": bool(cell in golden_cells and seed == first_hit), "render_sha256": first["render_sha256"],
                           "decoders": {d: {"exact": outcome[(seed, d)]["exact"], "bit_errors": outcome[(seed, d)]["bit_errors"], "bytes": outcome[(seed, d)]["bytes"],
                                            "extra_bytes": outcome[(seed, d)].get("extra_bytes", 0)} for d in decoders}})
    return {"schema": "campaign.trustref/1",
            "origin": {"description": "recorded with the reference toolchain named below", "spec_name": summary["name"], "spec_sha256": summary["spec_sha256"], "started_utc": summary["started_utc"],
                       "host": {"python": summary["host"]["python"], "platform": summary["host"]["platform"]}, "tools": {role: info["sha256"] for role, info in summary["tools"].items()}},
            "bursts": picked}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--summary", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--per-cell", type=int, default=4)
    ap.add_argument("--golden", type=int, default=3)
    a = ap.parse_args(argv)
    try:
        reference = build(json.loads(a.summary.read_text(encoding="utf-8")), a.per_cell, a.golden)
    except (OSError, ValueError, KeyError) as error:
        print(f"make_trust_reference: {error}", file=sys.stderr)
        return 2
    a.out.write_text(json.dumps(reference, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(reference['bursts'])} bursts ({sum(1 for b in reference['bursts'] if b['golden'])} golden) -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
