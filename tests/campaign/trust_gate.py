#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Trust gate: does this toolchain (for example the Linux build) reproduce the reference toolchain (the lane's Windows snapshot tools)? Stdlib only.

usage: trust_gate.py --spec specs/smoke-offline-linux.json --reference specs/trust-reference.json --out OUTDIR [--work WORKDIR] [--jobs N]
Renders every burst listed in the reference with the spec's tools, decodes it with the spec's decoders and compares render sha256 and decoder outcome with the reference.
Environment: CAMPAIGN_BIN, CAMPAIGN_EXTRA_PATH as for run_offline.py.
Exit code: 0 the toolchain is identical (renders and goldens byte-identical; decoder drift against the reference core is reported in trust-gate.json / trust-gate.md, worse
bursts flagged for review), 1 a render differs (the toolchain does not reproduce the reference), 2 infrastructure error (spec, reference, tools).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import campaign, spec as specmod, tools, trust  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--reference", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--jobs", type=int, default=0)
    a = ap.parse_args(argv)
    try:
        spec, spec_sha = specmod.load(a.spec)
        reference = json.loads(a.reference.read_text(encoding="utf-8"))
        bursts = trust.validate_reference(reference, spec)
        found = tools.locate(spec)
    except (specmod.SpecError, trust.TrustError, tools.ToolError, OSError, ValueError) as error:
        print(f"trust gate setup error: {error}", file=sys.stderr)
        return 2
    a.out.mkdir(parents=True, exist_ok=True)
    own_work = a.work is None
    work = a.work if a.work is not None else Path(tempfile.mkdtemp(prefix="trust-gate-"))
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs if a.jobs > 0 else (os.cpu_count() or 1)
    cells = {cell["id"]: cell for cell in spec["cells"]}
    try:
        cleans = campaign.prepare_cells(spec, found, work, only={burst["cell"] for burst in bursts})
    except tools.ToolError as error:
        print(f"trust gate setup error: {error}", file=sys.stderr)
        return 2
    rows = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [(burst, pool.submit(campaign.burst_task, found, spec, cells[burst["cell"]], cleans[burst["cell"]][1], cleans[burst["cell"]][0], burst["seed"], work, a.out)) for burst in bursts]
        for burst, future in futures:
            rows.append(trust.compare_burst(burst, future.result()))
    summary = trust.verdict(rows)
    unreferenced = trust.unreferenced_decoders(reference, spec)
    result = {"schema": "campaign.trustgate/1", "spec": spec["name"], "spec_sha256": spec_sha, "reference_origin": reference.get("origin"), "tools": found, "host": tools.host_record(), "summary": summary, "bursts": rows,
              "unreferenced_decoders": unreferenced}
    (a.out / "trust-gate.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    (a.out / "trust-gate.md").write_text(trust.markdown(spec["name"], summary, rows, unreferenced), encoding="utf-8")
    if own_work:
        shutil.rmtree(work, ignore_errors=True)
    print(f"trust gate: renders {summary['renders_identical']}/{summary['bursts']} identical, decodes {summary['decodes_identical']}/{summary['decodes']} identical, "
          f"errors {summary['infrastructure_errors']}; toolchain {'IDENTICAL' if trust.accepted(summary) else 'DIFFERENT'}; {trust.drift_note(summary)}"
          + "".join(f"; {decoder}: no trust reference yet" for decoder in unreferenced))
    if summary["infrastructure_errors"]:
        return 2
    return 0 if trust.accepted(summary) else 1


if __name__ == "__main__":
    raise SystemExit(main())
