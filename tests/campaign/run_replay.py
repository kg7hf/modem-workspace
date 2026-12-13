#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Entry 2: Tier B+ replay. Renders each burst of a spec with the offline chain, pads it with a silent lead-in (48 kHz mono PCM16, the host file source's format) and plays it through the
terminal host, file source, in real time, ONE host at a time, once per column (for example dual_receiver=true and =false). Windows dev PC or any host that can run the exe.

usage: run_replay.py --spec specs/replay-example.json --out OUTDIR [--work WORKDIR] [--only-cell ID ...] [--limit N]
Environment: CAMPAIGN_BIN (render tools), CAMPAIGN_HOST_EXE (whatever the spec's replay.host_exe names), CAMPAIGN_EXTRA_PATH (optional PATH prefix for the children).
Exit code: 0 done, 2 infrastructure error (spec, tools, host sha256 mismatch, a host that could not run). Outcomes (exact/N per cell and column) are data, not an exit code; rollup.py compares columns.
Writes in OUTDIR: summary.json (campaign.summary/1, decoder = column name, so rollup.py works), summary.md, bursts.jsonl, logs/<cell>-<seed>.<column>.log and .bin (host log, DTE bytes).
"""
from __future__ import annotations

import argparse
import datetime
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import campaign, channel, replay as replaymod, score, spec as specmod, tools, wavio  # noqa: E402

FS = 48000


def padded_pcm16(render: Path, target: Path, lead_seconds: float) -> float:
    """Writes the render with lead_seconds of silence in front as 48 kHz mono PCM16; returns the duration in seconds."""
    rate, channels, width, samples = wavio.read_wav(render)
    if rate != FS or channels != 1:
        raise tools.ToolError(f"{render}: expected 48 kHz mono, got {rate} Hz x {channels}")
    if width == 3:
        samples = [max(-32768, min(32767, int(round(value / 256.0)))) for value in samples]
    padded = wavio.with_lead_silence(samples, rate, lead_seconds)
    wavio.write_wav(target, rate, padded, 2, 1)
    return len(padded) / rate


def markdown(summary: dict) -> str:
    lines = [f"# Replay summary: {summary['name']}", "",
             f"- spec sha256 `{summary['spec_sha256'][:16]}...`, started {summary['started_utc']}, wall time {summary['wall_seconds']:.0f} s, serial, host `{summary['tools']['host']['sha256'][:12]}`",
             f"- host: python {summary['host']['python']}, {summary['host']['platform']}", "",
             "| cell | column | exact/N | 95 % interval | bit errors | missing B | run-on B | windows | from second | stalls |", "|---|---|---|---|---|---|---|---|---|---|"]
    by = {}
    for b in summary["bursts"]:
        by.setdefault((b["cell"], b["decoder"]), []).append(b)
    for row in summary["cells"]:
        items = by[(row["cell"], row["decoder"])]
        lines.append(f"| {row['cell']} | {row['decoder']} | {row['exact']}/{row['n']} | {row['wilson_low']:.2f}-{row['wilson_high']:.2f} | {row['bit_errors']} | {row['missing_bytes']} | {row['extra_bytes']} | "
                     f"{sum(b.get('windows', 0) for b in items)} | {sum(b.get('from_second', 0) for b in items)} | {sum(b.get('capture_stalls', 0) for b in items)} |")
    misses = [b for b in summary["bursts"] if not b["exact"]]
    lines += ["", f"Not exact: {len(misses)} of {len(summary['bursts'])} replays", ""]
    for b in misses:
        lines.append(f"- {b['cell']} seed {b['seed']} [{b['decoder']}]: {b['bytes']} bytes, {b['bit_errors']} bit errors, ended on {b.get('ended_on')}" + (f", ERROR {b['error']}" if b.get("error") else ""))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--only-cell", action="append", default=None)
    ap.add_argument("--limit", type=int, default=0, help="stop after this many bursts (smoke)")
    a = ap.parse_args(argv)
    try:
        spec, spec_sha = specmod.load(a.spec)
        if "replay" not in spec:
            raise specmod.SpecError("this spec has no replay section")
        found = tools.locate(spec)
        rp = spec["replay"]
        host_exe = Path(specmod.expand_env(rp["host_exe"]))
        if not host_exe.is_file():
            raise tools.ToolError(f"replay.host_exe {host_exe} not found")
        host_sha = tools.sha256_file(host_exe)
        if "host_sha256" in rp and rp["host_sha256"] != host_sha:
            raise tools.ToolError(f"host sha256 {host_sha} is not the expected {rp['host_sha256']}")
    except (specmod.SpecError, tools.ToolError, OSError) as error:
        print(f"setup error: {error}", file=sys.stderr)
        return 2
    cells = [cell for cell in spec["cells"] if a.only_cell is None or cell["id"] in a.only_cell]
    plan = [(cell, seed) for cell in cells for seed in specmod.seeds_of(cell)]
    if a.limit:
        plan = plan[: a.limit]
    a.out.mkdir(parents=True, exist_ok=True)
    own_work = a.work is None
    work = a.work if a.work is not None else Path(tempfile.mkdtemp(prefix="replay-work-"))
    work.mkdir(parents=True, exist_ok=True)
    started = datetime.datetime.now(datetime.timezone.utc)
    t0 = time.monotonic()
    host_command = [*rp["host_prefix"], str(host_exe)]
    bursts: list[dict] = []
    try:
        cleans = campaign.prepare_cells(spec, found, work, only={cell["id"] for cell, _ in plan})
        with (a.out / "bursts.jsonl").open("w", encoding="utf-8") as sink:
            for index, (cell, seed) in enumerate(plan):
                payload, clean = cleans[cell["id"]]
                tag = f"{cell['id']}-{seed}"
                render_path, _, _ = campaign.render_one(found, spec, cell, clean, seed, work)
                padded = work / f"{tag}-padded.wav"
                duration = padded_pcm16(render_path, padded, float(rp["lead_seconds"]))
                render_sha = tools.sha256_file(render_path)
                render_path.unlink()
                for column in rp["columns"]:
                    record = replaymod.run_one(host_command, padded, payload, replaymod.data_rate_of(cell), tag, column, rp, duration, (rp["base_port"], rp["base_port"] + 1), a.out / "logs")
                    record.update({"cell": cell["id"], "seed": seed, "render_sha256": render_sha, "snr_commanded": channel.commanded_snr(cell)})
                    bursts.append(record)
                    sink.write(json.dumps(record) + "\n")
                    sink.flush()
                    print(f"[{time.monotonic() - t0:6.0f}s] {tag:28s} {column['name']:8s} exact={record['exact']} errs={record['bit_errors']} ended={record.get('ended_on')} {record.get('error', '')}", flush=True)
                    time.sleep(1.0)
                padded.unlink()
    except tools.ToolError as error:
        print(f"tool error: {error}", file=sys.stderr)
        return 2
    cell_rows = score.aggregate(bursts)
    infrastructure = [b for b in bursts if b.get("error")]
    summary = {"schema": "campaign.summary/1", "kind": "replay", "name": spec["name"], "spec_sha256": spec_sha, "started_utc": started.isoformat(timespec="seconds"),
               "wall_seconds": round(time.monotonic() - t0, 1), "jobs": 1, "host": tools.host_record(), "tools": {**found, "host": {"path": str(host_exe), "sha256": host_sha}},
               "cells": cell_rows, "gates": {"mode": "record", "results": [], "failed": [], "passed": True}, "bursts": bursts, "infrastructure_errors": len(infrastructure),
               "exit_code": 2 if infrastructure else 0}
    (a.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    (a.out / "summary.md").write_text(markdown(summary), encoding="utf-8")
    if own_work:
        shutil.rmtree(work, ignore_errors=True)
    print(f"{len(bursts)} replays, wall {summary['wall_seconds']:.0f} s; {a.out / 'summary.md'}")
    return summary["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
