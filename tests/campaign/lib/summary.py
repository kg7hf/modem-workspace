# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The campaign summary shared by run_offline.py and merge_shards.py: one place builds the dict (schema campaign.summary/1) and renders its markdown. Stdlib only."""
from __future__ import annotations

from . import score, spec as specmod, tools


def burst_key(burst: dict) -> tuple[str, int, str]:
    return burst["cell"], burst["seed"], burst["decoder"]


def build(spec: dict, spec_sha: str, found: dict, bursts: list[dict], *, jobs: int, started_utc: str, wall_seconds: float, shard: dict | None = None, host: dict | None = None) -> dict:
    """The summary of a run (or of merged shards). `shard` is {"index", "count", "bursts"} for one shard of a sharded run, {"shards": N} for a merge, None otherwise."""
    cell_rows = score.aggregate(bursts, specmod.cell_targets(spec))
    gates = score.evaluate_gates(cell_rows, spec["gates"], spec["gates_mode"])
    infrastructure = [b for b in bursts if b.get("error")]
    exit_code = 2 if infrastructure else (1 if (spec["gates_mode"] == "enforce" and not gates["passed"]) else 0)
    summary = {"schema": "campaign.summary/1", "name": spec["name"], "spec_sha256": spec_sha, "started_utc": started_utc, "wall_seconds": round(wall_seconds, 1), "jobs": jobs,
               "host": host if host is not None else tools.host_record(), "tools": found, "cells": cell_rows, "gates": gates, "bursts": bursts,
               "infrastructure_errors": len(infrastructure), "exit_code": exit_code}
    if shard is not None:
        summary["shard"] = shard
    return summary


def _number(value: float | None, pattern: str) -> str:
    return "-" if value is None else pattern % value


def markdown(summary: dict) -> str:
    shard = summary.get("shard")
    where = ""
    if shard and "index" in shard:
        where = f", **shard {shard['index']} of {shard['count']}** ({shard['bursts']} bursts)"
    elif shard and "shards" in shard:
        where = f", merged from {shard['shards']} shards"
    lines = [f"# Campaign summary: {summary['name']}", "",
             f"- spec sha256 `{summary['spec_sha256'][:16]}...`, started {summary['started_utc']}, wall time {summary['wall_seconds']:.0f} s, jobs {summary['jobs']}{where}",
             f"- host: python {summary['host']['python']}, {summary['host']['platform']}, {summary['host']['cpu_count']} logical CPUs",
             "- tools: " + "; ".join(f"{role} `{info['sha256'][:12]}`" for role, info in summary["tools"].items()), "",
             "| cell | decoder | exact/N | 95 % interval | acquired | EOM | cond. BER | upper 95 % | Table verdict | bit errors | missing B | run-on B | run errors |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for row in summary["cells"]:
        verdict = row.get("verdict", "-")
        lines.append(f"| {row['cell']} | {row['decoder']} | {row['exact']}/{row['n']} | {row['wilson_low']:.2f}-{row['wilson_high']:.2f} | {row.get('acquired', '-')} | {row.get('eom', '-')} | "
                     f"{_number(row.get('ber'), '%.2e')} | {_number(row.get('upper95_ber'), '%.2e')} | {verdict}{'' if verdict == '-' else ' (<= %.0e)' % row['target_ber']} | "
                     f"{row['bit_errors']} | {row['missing_bytes']} | {row['extra_bytes']} | {row['errors']} |")
    gates = summary["gates"]
    if gates["results"]:
        lines += ["", f"Gates ({gates['mode']}): " + ("all passed" if gates["passed"] else f"{len(gates['failed'])} failed")]
        for result in gates["results"]:
            lines.append(f"- {result['cell']} ({result['decoder']}): exact {result['exact']} against min {result['min_exact']}: {'pass' if result['passed'] else 'FAIL'}")
    else:
        lines += ["", "Gates: none defined"]
    misses = [b for b in summary["bursts"] if not b["exact"]]
    lines += ["", f"Not exact: {len(misses)} of {len(summary['bursts'])} decodes", ""]
    for b in misses:
        lines.append(f"- {b['cell']} seed {b['seed']} {b['decoder']}: {b['bytes']} bytes, {b['bit_errors']} bit errors" + (f", ERROR {b['error']}" if b.get("error") else ""))
    return "\n".join(lines) + "\n"
