#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Whole-burst decode of stored renders: the ceiling a windowed receiver is measured against.

For every case of a spec (a stored 48 kHz render, no cut) it runs the gap_repair_driver in its uncut mode, decode_serial_burst on the whole render, with SerialBurstDecodeOptions::turbo_payload
OFF (the reference walk) and ON (the whole-burst turbo with the terminal worker's engine settings), and optionally the product streaming decoder (m110_app_decode). It records payload bit
errors per engine. tests/campaign/compare_windowed.py joins this with a run_file_smoke.py run of the same cards (the terminal's windowed turbo) and lists the cards on which the terminal misses
but the whole-burst turbo is exact.

usage: run_whole_burst.py --spec gap-specs/whole-burst-600S-100.json --out RUNDIR [--exe DRIVER]
Environment: CAMPAIGN_INPUTS (stored renders and payloads), GAPREPLAY (the driver, tests/campaign/tools/gap_repair_driver.cpp), CAMPAIGN_BIN (the reference decoder), CAMPAIGN_EXTRA_PATH.
Exit: 0 done (record-only), 1 a driver call produced no result line, 2 setup error (spec, missing or mismatching input, missing tool).
Writes in OUTDIR: logs/ (driver and reference output per case), cases.jsonl, summary.json (schema whole-burst.summary/1), summary.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import run_gap_repair as gap  # noqa: E402
from lib import inputs  # noqa: E402

SCHEMA = "whole-burst.summary/1"
SPEC_SCHEMA = "campaign.whole-burst.spec/1"


def decode_case(driver: list[str], case: dict, spec: dict, logs: Path, reference: Path | None) -> None:
    for turbo in spec["modes"]:
        tag = "on" if turbo else "off"
        gap.run_logged([*driver, "--wav", case["wav_path"], "--expect", case["payload_path"], "--label", case["id"], "--turbo", str(turbo), "--uncut-only", "1"], spec,
                       logs / f"{case['id']}.uncut-{tag}.txt")
    if reference:
        gap.run_logged([str(reference), case["wav_path"], "--expect-file", case["payload_path"], "--single-burst", *spec["reference"]["args"], "--maximum-payload-octets", str(spec["payload_bytes"])],
                       spec, logs / f"{case['id']}.reference.txt")


def load_case(case: dict, spec: dict, logs: Path) -> dict:
    row = {"id": case["id"], "wav_sha256": case.get("wav_sha256")}
    for turbo in spec["modes"]:
        tag = "on" if turbo else "off"
        row[f"whole_{tag}"] = gap.parse_log(logs / f"{case['id']}.uncut-{tag}.txt", "uncut")
    row["reference"] = gap.parse_reference(logs / f"{case['id']}.reference.txt")
    return row


def exact(result: dict | None, payload_bytes: int) -> bool:
    return bool(result) and result.get("status") == "ok" and result["bit_errors"] == 0 and result["bytes"] == payload_bytes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--exe", help="the gap_repair_driver (default: the spec's driver, normally $GAPREPLAY)")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 10):
        print("Setup error: Python 3.10 or newer is required.", file=sys.stderr)
        return 2
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        if spec.get("schema") != SPEC_SCHEMA:
            raise inputs.InputError(f"{args.spec}: schema must be {SPEC_SCHEMA}")
        spec_sha = hashlib.sha256(args.spec.read_bytes()).hexdigest()
        raw_driver = [args.exe] if args.exe else (spec["driver"] if isinstance(spec["driver"], list) else [spec["driver"]])
        driver = [inputs.expand(part) for part in raw_driver]
        if args.out.exists():
            raise inputs.InputError(f"{args.out} exists; evidence is never overwritten")
        if not Path(driver[-1]).is_file():
            raise inputs.InputError(f"the driver {driver[-1]} does not exist")
        base = spec.get("inputs_dir", "$CAMPAIGN_INPUTS")
        cases = [gap.resolve_case(spec, case, base) for case in spec["cases"]]
        reference = inputs.tool(spec["reference"]["tool"]) if spec.get("reference") else None
    except (inputs.InputError, OSError, KeyError, ValueError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    logs = args.out / "logs"
    logs.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    rows = []
    with (args.out / "cases.jsonl").open("w", encoding="utf-8") as sink:
        for case in cases:
            decode_case(driver, case, spec, logs, reference)
            row = load_case(case, spec, logs)
            rows.append(row)
            sink.write(json.dumps(row) + "\n")
            sink.flush()
            print(f"{case['id']}: " + " ".join(f"{t}={(row.get(f'whole_{t}') or {}).get('bit_errors', 'NO LINE')}" for t in ("off", "on") if f"whole_{t}" in row)
                  + f" product={(row['reference'] or {}).get('bit_errors', '-')}", flush=True)
    payload_bytes = spec["payload_bytes"]
    missing = sum(1 for row in rows for turbo in spec["modes"] if row.get(f"whole_{'on' if turbo else 'off'}") is None)
    summary = {"schema": SCHEMA, "name": spec["name"], "spec_sha256": spec_sha, "started_utc": started, "finished_utc": datetime.now(timezone.utc).isoformat(),
               "driver": gap.driver_identity(driver), "core": spec.get("core"), "machine": platform.node(), "python": sys.version.split()[0], "cpus": os.cpu_count(), "cases": len(rows),
               "without_result_line": missing,
               "exact": {"whole_off": sum(exact(r.get("whole_off"), payload_bytes) for r in rows), "whole_on": sum(exact(r.get("whole_on"), payload_bytes) for r in rows),
                         "product_streaming": sum(1 for r in rows if r["reference"] and r["reference"]["exact"])}}
    lines = [f"# {spec['name']}", "", f"{len(rows)} renders, no cut; driver sha256 `{(summary['driver']['sha256'] or 'n/a')[:16]}`; spec sha256 `{spec_sha[:16]}`; machine `{platform.node()}`.", "",
             "Payload bit errors per engine: whole-burst walk (turbo OFF), whole-burst turbo (turbo ON), product streaming decoder.", "", "| case | whole off | whole on | product streaming |", "|---|---|---|---|"]
    for row in rows:
        def figure(result: dict | None) -> str:
            return "NO LINE" if result is None else ("fail" if result.get("status") == "fail" else str(result["bit_errors"]))
        lines.append(f"| {row['id']} | {figure(row.get('whole_off'))} | {figure(row.get('whole_on'))} | {'-' if not row['reference'] else row['reference']['bit_errors']} |")
    lines += ["", f"Exact payloads of {len(rows)}: whole-burst walk {summary['exact']['whole_off']}, whole-burst turbo {summary['exact']['whole_on']}, product streaming decoder {summary['exact']['product_streaming']}."]
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (args.out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(lines[-1])
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
