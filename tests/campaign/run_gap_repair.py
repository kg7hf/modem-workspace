#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Gap-repair proof: does the core's capture-gap repair (decode_serial_burst_gap_search) deliver the right payload with turbo_payload OFF and ON?

For every case of a spec (a stored 48 kHz render, a cut position, the removed and declared frame counts, the host's seed estimates) it runs the gapreplay driver once per mode and records:
resolved, chosen fill, payload bit errors, runner-up and the search wall time, next to the uncut ceiling of the SAME engine (decode_serial_burst on the render, same options) and, when the spec
names one, the product decoder on the uncut render. A search that finds no hypothesis decoding to the EOM is a result (no payload), not a run failure. Every figure comes from the saved driver
logs, so a summary can be rebuilt from an old run without decoding again (--reparse).

usage: run_gap_repair.py --spec gap-specs/gap-repair-s20.json --out RUNDIR [--exe DRIVER]
       run_gap_repair.py --spec gap-specs/gap-repair-s20.json --reparse RUNDIR        (writes RUNDIR/reparsed, never overwrites)
Environment: CAMPAIGN_INPUTS (stored renders and payloads, see inputs_dir), GAPREPLAY (the driver, tests/campaign/tools/gapreplay.cpp built against the core under test),
             CAMPAIGN_BIN (the reference decoder), CAMPAIGN_EXTRA_PATH (optional PATH prefix for the children).
Exit: 0 done (record-only: no accuracy gate yet), 1 a driver call produced no result line, 2 setup error (spec, missing or mismatching input, missing tool).
Writes in OUTDIR: logs/ (driver and reference output per case), cases.jsonl, summary.json (schema gap-repair.summary/1), summary.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import inputs  # noqa: E402

SCHEMA = "gap-repair.summary/1"
SPEC_SCHEMA = "campaign.gap-repair.spec/1"
FALSE_RESOLVE_EXCESS_BITS = 64   # reporting threshold, not a gate: a resolved repair this many bit errors above the same engine's uncut decode


def parse_line(line: str) -> dict | None:
    parts = line.strip().split(",", 6)
    if len(parts) < 7:
        return None
    if parts[2] == "fail":
        wall = re.search(r"wall_ms=(\d+)", line)
        return {"api": parts[1], "status": "fail", "message": parts[6].split(" wall_ms=")[0], "bytes": 0, "bit_errors": None, "seconds": int(wall.group(1)) / 1000 if wall else None}
    if parts[2] != "ok":
        return None
    out: dict = {"api": parts[1], "status": "ok", "eom": parts[3] == "eom=1", "bytes": int(parts[4]), "bit_errors": int(parts[5])}
    for token in parts[6].replace(",", " ").split():
        if "=" in token:
            key, value = token.split("=", 1)
            out[key] = value
    if "wall_ms" in out:
        out["seconds"] = int(out["wall_ms"]) / 1000
    return out


def parse_log(log: Path, api: str) -> dict | None:
    if not log.is_file():
        return None
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        if f",{api}," in line:
            result = parse_line(line)
            if result:
                return result
    return None


def run_logged(command: list[str], spec: dict, log: Path) -> None:
    done = subprocess.run(command, capture_output=True, text=True, timeout=spec.get("timeout_seconds", 600), env=inputs.child_environment())
    log.write_text(" ".join(command) + "\n" + done.stdout + done.stderr, encoding="utf-8")


def resolve_case(spec: dict, case: dict, base: str) -> dict:
    """The case with absolute, hash-verified paths."""
    payload = case.get("payload", spec.get("payload"))
    return dict(case, wav_path=str(inputs.stored_input(base, case["wav"], case.get("wav_sha256"), f"{case['id']} render")),
                payload_path=str(inputs.stored_input(base, payload["path"], payload.get("sha256"), f"{case['id']} payload")))


def decode_case(driver: list[str], case: dict, spec: dict, logs: Path, reference: Path | None) -> None:
    for turbo in spec["modes"]:
        tag = "on" if turbo else "off"
        base = [*driver, "--wav", case["wav_path"], "--expect", case["payload_path"], "--label", case["id"], "--turbo", str(turbo)]
        run_logged(base + ["--only-search", "1", "--remove-at", str(case["cut"]), "--remove-frames", str(case["removed"]), "--declare-frames", str(case["declared"]),
                           "--candidates", ",".join(str(s) for s in case["seeds"])], spec, logs / f"{case['id']}.search-{tag}.txt")
        if spec.get("uncut", True):
            run_logged(base + ["--uncut-only", "1"], spec, logs / f"{case['id']}.uncut-{tag}.txt")
    if reference:
        run_logged([str(reference), case["wav_path"], "--expect-file", case["payload_path"], "--single-burst", *spec["reference"]["args"], "--maximum-payload-octets", str(spec["payload_bytes"])],
                   spec, logs / f"{case['id']}.reference.txt")


def load_case(case: dict, spec: dict, logs: Path) -> dict:
    row = {"id": case["id"], "wav_sha256": case.get("wav_sha256"), "cut": case["cut"], "seeds": case["seeds"]}
    for turbo in spec["modes"]:
        tag = "on" if turbo else "off"
        row[f"search_{tag}"] = parse_log(logs / f"{case['id']}.search-{tag}.txt", "search")
        row[f"uncut_{tag}"] = parse_log(logs / f"{case['id']}.uncut-{tag}.txt", "uncut") if spec.get("uncut", True) else None
    row["reference"] = parse_reference(logs / f"{case['id']}.reference.txt")
    return row


def parse_reference(log: Path) -> dict | None:
    """The product decoder's verdict on a render: exact flag and payload bit errors, from its saved output."""
    match = re.search(r"exact_payload=(\w+) .*?bit_errors=(\d+)", log.read_text(encoding="utf-8", errors="replace")) if log.is_file() else None
    return {"exact": match.group(1) == "yes", "bit_errors": int(match.group(2))} if match else None


def driver_identity(driver: list[str]) -> dict:
    last = Path(driver[-1])
    target = last if last.is_file() else Path(driver[0])
    return {"command": driver, "sha256": inputs.sha256_file(target) if target.is_file() else None}


def summarize(rows: list[dict], spec: dict, spec_sha: str, driver: list[str], started: str) -> tuple[dict, str]:
    missing = sum(1 for row in rows for turbo in spec["modes"] if row.get(f"search_{'on' if turbo else 'off'}") is None)
    identity = driver_identity(driver)
    summary = {"schema": SCHEMA, "name": spec["name"], "spec_sha256": spec_sha, "started_utc": started, "finished_utc": datetime.now(timezone.utc).isoformat(),
               "driver": identity, "core": spec.get("core"), "machine": platform.node(), "python": sys.version.split()[0], "cpus": os.cpu_count(),
               "false_resolve_excess_bits": FALSE_RESOLVE_EXCESS_BITS, "cases": len(rows), "search_without_result_line": missing, "per_mode": {}}
    lines = [f"# {spec['name']}", "", f"Core {spec.get('core')}; driver sha256 `{(identity['sha256'] or 'n/a')[:16]}`; spec sha256 `{spec_sha[:16]}`; machine `{platform.node()}`.", "",
             "Cells: resolved / chosen fill / payload bit errors / runner-up fill:bytes / search seconds.  'no result' = no hypothesis decoded to the EOM.", "",
             "| case | uncut off | uncut on | product uncut | search off | search on |", "|---|---|---|---|---|---|"]

    def cell(s: dict | None) -> str:
        if s is None:
            return "NO LINE"
        if s["status"] == "fail":
            return f"no result / {s['seconds']:.1f} s"
        return f"{'yes' if s.get('resolved') == '1' else 'no'} / {s.get('fill')} / {s['bit_errors']} / {s.get('runner_fill')}:{s.get('runner_bytes')}B / {s['seconds']:.1f}"

    def ceiling(u: dict | None) -> str:
        return "-" if not u or u["status"] != "ok" else str(u["bit_errors"])

    for row in rows:
        ref = row.get("reference")
        lines.append(f"| {row['id']} | {ceiling(row.get('uncut_off'))} | {ceiling(row.get('uncut_on'))} | {'-' if not ref else ref['bit_errors']} | {cell(row.get('search_off'))} | {cell(row.get('search_on'))} |")
    for turbo in spec["modes"]:
        tag = "on" if turbo else "off"
        done = [r for r in rows if r.get(f"search_{tag}") and r[f"search_{tag}"]["status"] == "ok"]
        no_result = [r["id"] for r in rows if r.get(f"search_{tag}") and r[f"search_{tag}"]["status"] == "fail"]
        resolved = [r for r in done if r[f"search_{tag}"].get("resolved") == "1"]
        exact = [r for r in done if r[f"search_{tag}"]["bit_errors"] == 0 and r[f"search_{tag}"]["bytes"] == spec["payload_bytes"]]
        false = [r["id"] for r in resolved if r.get(f"uncut_{tag}") and r[f"uncut_{tag}"]["status"] == "ok"
                 and r[f"search_{tag}"]["bit_errors"] - r[f"uncut_{tag}"]["bit_errors"] > FALSE_RESOLVE_EXCESS_BITS]
        errors = sorted(r[f"search_{tag}"]["bit_errors"] for r in done)
        seconds = [r[f"search_{tag}"]["seconds"] for r in rows if r.get(f"search_{tag}") and r[f"search_{tag}"].get("seconds") is not None]
        stats = {"cases": len(rows), "with_payload": len(done), "no_result": no_result, "resolved": len(resolved), "exact": len(exact), "false_resolves": false,
                 "median_bit_errors": errors[len(errors) // 2] if errors else None, "mean_search_seconds": round(sum(seconds) / len(seconds), 2) if seconds else None}
        summary["per_mode"][tag] = stats
        lines += ["", f"turbo {tag.upper()}: {len(rows)} cases; payload returned {len(done)} (no result: {len(no_result)}); resolved {len(resolved)}; payload exact {len(exact)}; "
                      f"false resolves (resolved, more than {FALSE_RESOLVE_EXCESS_BITS} bit errors above the same engine uncut) {len(false)}; median bit errors {stats['median_bit_errors']}; "
                      f"mean search {stats['mean_search_seconds']} s"]
    return summary, "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--exe", help="the gapreplay driver (default: the spec's driver, normally $GAPREPLAY)")
    parser.add_argument("--only", action="append", default=[], metavar="ID", help="run only these case ids (repeatable), for a quick check")
    parser.add_argument("--reparse", type=Path, metavar="RUNDIR", help="rebuild the summary from RUNDIR/logs without decoding; writes RUNDIR/reparsed")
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
        base = spec.get("inputs_dir", "$CAMPAIGN_INPUTS")
        if args.only:
            spec["cases"] = [case for case in spec["cases"] if case["id"] in args.only]
            if len(spec["cases"]) != len(set(args.only)):
                raise inputs.InputError(f"--only names a case the spec does not have: {args.only}")
        started = datetime.now(timezone.utc).isoformat()
        if args.reparse:
            out, logs = args.reparse / "reparsed", args.reparse / "logs"
            if out.exists() or not logs.is_dir():
                raise inputs.InputError(f"{out} exists or {logs} is missing")
            cases = [dict(case) for case in spec["cases"]]
            reference = None
        else:
            if args.out is None or args.out.exists():
                raise inputs.InputError("--out is required and must not exist; evidence is never overwritten")
            if not Path(driver[-1]).is_file():
                raise inputs.InputError(f"the driver {driver[-1]} does not exist")
            cases = [resolve_case(spec, case, base) for case in spec["cases"]]    # every stored input is verified before anything runs
            reference = inputs.tool(spec["reference"]["tool"]) if spec.get("reference") else None
            out, logs = args.out, args.out / "logs"
            logs.mkdir(parents=True)
    except (inputs.InputError, OSError, KeyError, ValueError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    if args.reparse:
        out.mkdir()
    rows = []
    with (out / "cases.jsonl").open("w", encoding="utf-8") as sink:
        for case in cases:
            if not args.reparse:
                decode_case(driver, case, spec, logs, reference)
            row = load_case(case, spec, logs)
            rows.append(row)
            sink.write(json.dumps(row) + "\n")
            sink.flush()
            print(f"{case['id']}: " + " ".join(f"{t}={('NO LINE' if row[f'search_{t}'] is None else ('none' if row[f'search_{t}']['status'] == 'fail' else row[f'search_{t}']['bit_errors']))}"
                                                for t in ("off", "on") if f"search_{t}" in row), flush=True)
    summary, text = summarize(rows, spec, spec_sha, driver, started)
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out / "summary.md").write_text(text, encoding="utf-8")
    print("\n".join(text.splitlines()[-4:]))
    return 1 if summary["search_without_result_line"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
