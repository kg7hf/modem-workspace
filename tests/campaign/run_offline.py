#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Entry 1: render + offline decode + score, driven by a spec file. Stdlib only; runs the same on the Windows dev PC and on the Linux runner.

usage: run_offline.py --spec specs/smoke-offline.json --out OUTDIR [--work WORKDIR] [--jobs N] [--cell ID ...] [--shard I/N] [--keep-renders] [--keep-failed] [--list]
Environment: CAMPAIGN_BIN (the tools directory named by the spec), CAMPAIGN_EXTRA_PATH (optional, prepended to the children's PATH).
Exit code: 0 done (gates passed or record-only), 1 a gate failed in enforce mode, 2 infrastructure error (spec, tool, sha mismatch, or a render/decode that could not run).
Writes in OUTDIR: summary.json (the artifact CI keeps), summary.md, bursts.jsonl (one line per decode as it finishes), logs/ (decoder reports).
--shard I/N runs only the I-th of N deterministic slices of the burst list (merge the slices with merge_shards.py).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import campaign, shards, spec as specmod, summary as summarymod, tools  # noqa: E402
from lib.summary import markdown  # noqa: E402,F401  (kept importable from here)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--jobs", type=int, default=0, help="parallel bursts (default: one per logical CPU)")
    ap.add_argument("--keep-renders", action="store_true")
    ap.add_argument("--keep-failed", action="store_true", help="keep the renders of bursts that were not exact")
    ap.add_argument("--shard", default=None, metavar="I/N", help="run only slice I of N (1-based) of the burst list; merge the slices with merge_shards.py")
    ap.add_argument("--cell", action="append", default=[], metavar="ID", help="run only this cell of the spec, all its seeds (repeatable); the compliance nightly runs one cell per job")
    ap.add_argument("--list", action="store_true", help="validate the spec and list the bursts, run nothing")
    a = ap.parse_args(argv)
    try:
        spec, spec_sha = specmod.load(a.spec)
    except (specmod.SpecError, OSError) as error:
        print(f"spec error: {error}", file=sys.stderr)
        return 2
    full_plan = shards.plan(spec)
    try:
        shard = shards.parse(a.shard) if a.shard else None
    except shards.ShardError as error:
        print(f"spec error: {error}", file=sys.stderr)
        return 2
    unknown = sorted(set(a.cell) - {cell["id"] for cell in spec["cells"]})
    if unknown:
        print(f"spec error: --cell {', '.join(unknown)}: not a cell of {a.spec}", file=sys.stderr)
        return 2
    if a.cell:
        full_plan = [(cell, seed) for cell, seed in full_plan if cell["id"] in a.cell]
    plan = shards.select(full_plan, *shard) if shard else full_plan
    if a.list:
        for cell, seed in plan:
            print(f"{cell['id']} seed {seed}")
        print(f"{len(plan)} bursts" + (f" (shard {shard[0]} of {shard[1]}; the spec has {len(full_plan)})" if shard else "") + f" x {len(spec['decoders'])} decoder(s)")
        return 0
    try:
        found = tools.locate(spec)
    except (tools.ToolError, specmod.SpecError) as error:
        print(f"tool error: {error}", file=sys.stderr)
        return 2
    a.out.mkdir(parents=True, exist_ok=True)
    own_work = a.work is None
    work = a.work if a.work is not None else Path(tempfile.mkdtemp(prefix="campaign-"))
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs if a.jobs > 0 else (os.cpu_count() or 1)
    started = datetime.datetime.now(datetime.timezone.utc)
    t0 = time.monotonic()
    try:
        cleans = campaign.prepare_cells(spec, found, work, only={cell["id"] for cell, _seed in plan})
    except tools.ToolError as error:
        print(f"tool error: {error}", file=sys.stderr)
        return 2
    bursts: list[dict] = []
    with (a.out / "bursts.jsonl").open("w", encoding="utf-8") as sink, ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(campaign.burst_task, found, spec, cell, cleans[cell["id"]][1], cleans[cell["id"]][0], seed, work, a.out, a.keep_renders, a.keep_failed) for cell, seed in plan]
        for future in futures:
            for record in future.result():
                bursts.append(record)
                sink.write(json.dumps(record) + "\n")
                sink.flush()
    summary = summarymod.build(spec, spec_sha, found, bursts, jobs=jobs, started_utc=started.isoformat(timespec="seconds"), wall_seconds=time.monotonic() - t0,
                               shard={"index": shard[0], "count": shard[1], "bursts": len(plan)} if shard else None)
    exit_code = summary["exit_code"]
    (a.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    (a.out / "summary.md").write_text(summarymod.markdown(summary), encoding="utf-8")
    if own_work:
        shutil.rmtree(work, ignore_errors=True)
    print(f"{len(bursts)} decodes, wall {summary['wall_seconds']:.0f} s, exit {exit_code}; {a.out / 'summary.md'}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
