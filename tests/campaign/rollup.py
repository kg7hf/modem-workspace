#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Entry 4: roll several summary.json files (same spec, different columns: binaries, builds, hosts) into one comparison. Stdlib only.

usage: rollup.py SUMMARY.json [SUMMARY.json ...] [--labels A,B,...] [--out rollup.md] [--json rollup.json]
The first summary is the reference column. Per (cell, decoder): exact/N for every column; per (cell, decoder, seed): the bursts where a later column differs from the first.
Exit code 0 always when the inputs could be read; 2 when an input is missing or is not a campaign.summary/1 file.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "campaign.summary/1":
        raise ValueError(f"{path}: not a campaign.summary/1 file")
    return data


def compare(summaries: list[dict], labels: list[str]) -> dict:
    index = []
    for summary in summaries:
        index.append({(b["cell"], b["decoder"], b["seed"]): b for b in summary["bursts"]})
    keys = []
    seen = set()
    for summary in summaries:
        for row in summary["cells"]:
            key = (row["cell"], row["decoder"])
            if key not in seen:
                seen.add(key)
                keys.append(key)
        for burst in summary["bursts"]:
            key = (burst["cell"], burst["decoder"])
            if key not in seen:
                seen.add(key)
                keys.append(key)
    table = []
    differences = []
    coverage = []
    cell_sets = []
    for summary in summaries:
        cell_sets.append({(row["cell"], row["decoder"]) for row in summary["cells"]})
    for cell, decoder in keys:
        row = {"cell": cell, "decoder": decoder, "columns": []}
        for position, summary in enumerate(summaries):
            match = [r for r in summary["cells"] if r["cell"] == cell and r["decoder"] == decoder]
            row["columns"].append({"label": labels[position], "exact": match[0]["exact"] if match else None, "n": match[0]["n"] if match else None,
                                   "bit_errors": match[0]["bit_errors"] if match else None})
        table.append(row)
        reference_has_cell = (cell, decoder) in cell_sets[0]
        for position in range(1, len(summaries)):
            other_has_cell = (cell, decoder) in cell_sets[position]
            if reference_has_cell != other_has_cell:
                coverage.append({"kind": "additional_cell" if other_has_cell else "missing_cell", "cell": cell,
                                 "decoder": decoder, "column": labels[position]})
        reference = index[0]
        reference_bursts = {key: value for key, value in reference.items() if key[:2] == (cell, decoder)}
        for position in range(1, len(summaries)):
            other_bursts = {key: value for key, value in index[position].items() if key[:2] == (cell, decoder)}
            for c, d, seed in sorted(reference_bursts.keys() - other_bursts.keys(), key=lambda key: key[2]):
                coverage.append({"kind": "missing_burst", "cell": c, "decoder": d, "seed": seed, "column": labels[position]})
            for c, d, seed in sorted(other_bursts.keys() - reference_bursts.keys(), key=lambda key: key[2]):
                coverage.append({"kind": "additional_burst", "cell": c, "decoder": d, "seed": seed, "column": labels[position]})
        for (c, d, seed), burst in sorted(reference.items(), key=lambda kv: kv[0][2]):
            if (c, d) != (cell, decoder):
                continue
            for position in range(1, len(summaries)):
                other = index[position].get((c, d, seed))
                if other is None:
                    continue
                if bool(other["exact"]) != bool(burst["exact"]) or other["bit_errors"] != burst["bit_errors"]:
                    differences.append({"cell": c, "decoder": d, "seed": seed, "column": labels[position], "reference_exact": burst["exact"], "exact": other["exact"],
                                        "reference_bit_errors": burst["bit_errors"], "bit_errors": other["bit_errors"]})
    return {"labels": labels, "table": table, "differences": differences, "coverage": coverage}


def render(result: dict) -> str:
    labels = result["labels"]
    lines = ["# Roll-up", "", "| cell | decoder | " + " | ".join(labels) + " |", "|---|---|" + "---|" * len(labels)]
    for row in result["table"]:
        lines.append(f"| {row['cell']} | {row['decoder']} | " + " | ".join(("-" if c["exact"] is None else f"{c['exact']}/{c['n']}") for c in row["columns"]) + " |")
    lines += ["", f"Bursts that differ from the first column ({len(result['differences'])}):", ""]
    for d in result["differences"]:
        better = d["exact"] and not d["reference_exact"]
        worse = d["reference_exact"] and not d["exact"]
        kind = "better" if better else ("WORSE" if worse else "bit errors differ")
        lines.append(f"- {d['cell']} seed {d['seed']} {d['decoder']} [{d['column']}]: {kind} (exact {d['reference_exact']} -> {d['exact']}, bit errors {d['reference_bit_errors']} -> {d['bit_errors']})")
    coverage = result.get("coverage", [])
    lines += ["", f"Coverage differences from the first column ({len(coverage)}):", ""]
    for item in coverage:
        if item["kind"].endswith("_cell"):
            lines.append(f"- {item['kind'].replace('_', ' ')} {item['cell']} {item['decoder']} [{item['column']}]")
        else:
            lines.append(f"- {item['kind'].replace('_', ' ')} {item['cell']} seed {item['seed']} {item['decoder']} [{item['column']}]")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("summaries", nargs="+", type=Path)
    ap.add_argument("--labels", default="")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--json", type=Path, dest="json_out")
    a = ap.parse_args()
    try:
        summaries = [load(p) for p in a.summaries]
    except (OSError, ValueError) as error:
        print(f"rollup: {error}", file=sys.stderr)
        return 2
    labels = [x for x in a.labels.split(",") if x] or [p.parent.name or p.stem for p in a.summaries]
    if len(labels) != len(summaries):
        print("rollup: --labels needs one label per summary", file=sys.stderr)
        return 2
    result = compare(summaries, labels)
    text = render(result)
    print(text)
    if a.out:
        a.out.write_text(text, encoding="utf-8")
    if a.json_out:
        a.json_out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
