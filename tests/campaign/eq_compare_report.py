#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Equalizer-compare report: adaptive DFE vs CIR-MMSE vs genie (and the shipped product) from a run_offline.py run of specs/equalizer-compare.json. Stdlib only.

usage: eq_compare_report.py RUN_DIR [--out DIR] [--pairs all]
RUN_DIR holds summary.json, bursts.jsonl and logs/ (what run_offline.py wrote). Writes in --out (default RUN_DIR):
  equalizer-compare-report.md    per cell and arm: exact, acquisition failures counted apart, bit errors after the FEC, pre-FEC symbol errors, geometry and delay spread;
                                 paired exact/not-exact counts of arm pairs (the genie of the same engine among them)
  equalizer-compare-report.json  the same numbers, machine readable, with the run's provenance (spec hash, tool hashes, host)
  per-burst.csv                  one line per burst and arm

Arms. rx_decode arms (adaptive, cir, genie-adaptive, genie-cir, cir-acquired) print, per block, reference_symbol_errors=N/M: the hard 8-PSK decisions of the equalizer
output against the transmitted symbols, before the FEC. The product arm (m110_app_decode) is the shipped streaming receiver; its log also carries the stream's own adaptive
DFE + Viterbi result (stream_exact, stream_bit_errors), reported as the arm product-stream.
Outcomes of one burst and arm: not_acquired / mode_unrecognized / mode_wrong (acquisition failures; identical for every rx_decode arm of a burst, since the capture and the scan
are the same), decode_error (the decoder stopped before an equalized payload), exact, not_exact (decoded, but not exact: an equalizer or FEC failure).
Geometry: select_body_receiver_geometry takes the measured preamble delay spread: <= 6 symbols selects the short geometry (24/12/8), more selects the long one (32/6/14).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

KNOWN_ARMS = ("adaptive", "cir", "genie-adaptive", "genie-cir", "cir-acquired", "product", "product-stream")


def is_rx_arm(arm: str) -> bool:
    """Every arm that is not the product (app_decode) is an rx_decode arm and prints the per-block symbol errors."""
    return not arm.startswith("product")


def arm_order(arms) -> list[str]:
    return [a for a in KNOWN_ARMS if a in arms] + sorted(a for a in arms if a not in KNOWN_ARMS)

SHORT_GEOMETRY_MAXIMUM_SPREAD = 6
REQUESTED_PAIRS = (("adaptive", "genie-adaptive"), ("cir", "genie-cir"), ("adaptive", "cir"), ("cir-acquired", "cir"), ("cir-acquired", "genie-cir"),
                   ("product", "adaptive"), ("product", "cir"), ("product-stream", "adaptive"), ("product", "product-stream"))
ACQUISITION_FAILURES = ("not_acquired", "mode_unrecognized", "mode_wrong")


def parse_log(text: str) -> dict:
    """The fields of one decoder log (rx_decode or app_decode) that bursts.jsonl does not carry."""
    r = {"acquisition_failed": False, "mode_unrecognized": False, "mode": None, "correlation": None, "frequency_hz": None, "delay_spread": None, "decode_failed": None,
         "symbol_errors": 0, "symbols": 0, "blocks": 0, "anchor": None, "engine": None, "reanchored": None, "reanchored_lag": None,
         "stream_exact": None, "stream_bit_errors": None, "stream_bytes": None, "feedforward_taps": None, "cursor": None, "iterative_passes": 0, "anchor_minimum_override": None}
    seen_burst = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("burst=") and not seen_burst:
            seen_burst = True
            if "acquisition=failed" in line:
                r["acquisition_failed"] = True
            for key, pattern in (("correlation", r"correlation=(-?[\d.]+)"), ("frequency_hz", r"frequency_offset_hz=(-?[\d.]+)")):
                m = re.search(pattern, line)
                if m:
                    r[key] = float(m.group(1))
            m = re.search(r"\bmode=(\S+)", line)
            if m:
                r["mode"] = m.group(1)
                r["mode_unrecognized"] = m.group(1) == "unrecognized"
        elif line.startswith("delay_spread_symbols=") and r["delay_spread"] is None:
            r["delay_spread"] = int(line.split("=", 1)[1])
        elif line.startswith("decode=failed"):
            r["decode_failed"] = line
        elif line.startswith("anchor_precursor_lag="):
            m = re.search(r"anchor_reanchored=(\d+) anchor_reanchored_lag=(\d+)", line)
            if m:
                r["reanchored"], r["reanchored_lag"] = int(m.group(1)), int(m.group(2))
        elif line.startswith("equalizer_engine="):
            m = re.match(r"equalizer_engine=(\S+) anchor=(\S+)", line)
            if m:
                r["engine"], r["anchor"] = m.group(1), m.group(2)
        elif line.startswith("anchor_minimum_override="):
            r["anchor_minimum_override"] = int(line.split("=", 1)[1])
        elif line.startswith("block="):                       # the final per-block line; the turbo iterations start with turbo_iteration=
            m = re.match(r"block=\d+ reference_symbol_errors=(\d+)/(\d+)", line)
            if m:
                r["symbol_errors"] += int(m.group(1))
                r["symbols"] += int(m.group(2))
                r["blocks"] += 1
            elif re.match(r"block=\d+ iterative_pass=\d+ ", line):         # an ADOPTED re-encode pass (rx_decode prints the line only when it adopts one)
                r["iterative_passes"] += 1
        elif line.startswith("stream_geometry"):
            m = re.search(r"feedforward_taps=(\d+) cursor=(\d+)", line)
            if m:
                r["feedforward_taps"], r["cursor"] = int(m.group(1)), int(m.group(2))
        elif "stream_exact=" in line:
            m = re.search(r"stream_bytes=(\d+) stream_bit_errors=(\d+) stream_exact=(\d)", line)
            if m:
                r["stream_bytes"], r["stream_bit_errors"], r["stream_exact"] = int(m.group(1)), int(m.group(2)), bool(int(m.group(3)))
    return r


def outcome(record: dict, parsed: dict) -> str:
    if record["bursts"] == 0 or parsed["acquisition_failed"]:
        return "not_acquired"
    if parsed["mode_unrecognized"]:
        return "mode_unrecognized"
    if not record["mode_ok"]:
        return "mode_wrong"
    if parsed["decode_failed"]:
        return "decode_error"
    return "exact" if record["exact"] else "not_exact"


def geometry(spread: int | None) -> str | None:
    if spread is None:
        return None
    return "short" if spread <= SHORT_GEOMETRY_MAXIMUM_SPREAD else "long"


def sign_test(only_a: int, only_b: int) -> float:
    """Two-sided exact binomial (McNemar) p-value for the discordant pairs."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    k = min(only_a, only_b)
    return min(1.0, 2.0 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def arm_name(decoder: str) -> str:
    return "product" if decoder.startswith("product") else decoder


def load(run_dir: Path) -> list[dict]:
    """One row per burst and arm (plus the product-stream rows derived from the product logs)."""
    rows = []
    for line in (run_dir / "bursts.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        arm = arm_name(record["decoder"])
        log = run_dir / "logs" / f"{record['cell']}-{record['seed']}.{record['decoder']}.log"
        parsed = parse_log(log.read_text(encoding="utf-8", errors="replace")) if log.is_file() else parse_log("")
        row = {"cell": record["cell"], "seed": record["seed"], "arm": arm, "outcome": outcome(record, parsed), "exact": bool(record["exact"]), "bit_errors": record["bit_errors"],
               "compared_bits": record["compared_bits"], "symbol_errors": parsed["symbol_errors"] if is_rx_arm(arm) else None,
               "symbols": parsed["symbols"] if is_rx_arm(arm) else None, "delay_spread": parsed["delay_spread"], "geometry": geometry(parsed["delay_spread"]),
               "correlation": parsed["correlation"], "frequency_hz": parsed["frequency_hz"], "anchor": parsed["anchor"], "reanchored": parsed["reanchored"],
               "reanchored_lag": parsed["reanchored_lag"], "iterative_passes": parsed["iterative_passes"] if is_rx_arm(arm) else None, "render_sha256": record.get("render_sha256")}
        rows.append(row)
        if arm == "product" and parsed["stream_exact"] is not None:
            stream = dict(row, arm="product-stream", exact=parsed["stream_exact"], bit_errors=parsed["stream_bit_errors"], outcome="exact" if parsed["stream_exact"] else "not_exact")
            if row["outcome"] in ACQUISITION_FAILURES + ("decode_error",):
                stream["outcome"] = row["outcome"]
            rows.append(stream)
    return rows


def cell_arm_stats(rows: list[dict]) -> dict:
    """{cell: {arm: stats}}"""
    grouped: dict = defaultdict(lambda: defaultdict(list))
    for row in rows:
        grouped[row["cell"]][row["arm"]].append(row)
    result: dict = {}
    for cell, arms in grouped.items():
        result[cell] = {}
        for arm, items in arms.items():
            counts = defaultdict(int)
            for item in items:
                counts[item["outcome"]] += 1
            acquired = [i for i in items if i["outcome"] not in ACQUISITION_FAILURES]
            bit_errors = sum(i["bit_errors"] for i in acquired if i["bit_errors"] is not None)
            compared = sum(i["compared_bits"] for i in acquired if i["compared_bits"] is not None)
            with_symbols = [i for i in acquired if i["symbols"]]
            symbol_errors = sum(i["symbol_errors"] for i in with_symbols)
            symbols = sum(i["symbols"] for i in with_symbols)
            sers = [i["symbol_errors"] / i["symbols"] for i in with_symbols]
            spreads = [i["delay_spread"] for i in acquired if i["delay_spread"] is not None]
            result[cell][arm] = {
                "bursts": len(items), "acquired": len(acquired), "acquisition_failures": {k: counts[k] for k in ACQUISITION_FAILURES if counts[k]},
                "decode_errors": counts["decode_error"], "exact": counts["exact"], "not_exact": counts["not_exact"],
                "exact_of_acquired": counts["exact"] / len(acquired) if acquired else None, "bit_errors": bit_errors, "compared_bits": compared,
                "conditional_ber": bit_errors / compared if compared else None,
                "symbol_errors": symbol_errors if symbols else None, "symbols": symbols or None, "symbol_error_rate": symbol_errors / symbols if symbols else None,
                "median_burst_ser": statistics.median(sers) if sers else None, "bursts_ser_at_least_half": sum(1 for s in sers if s >= 0.5) if sers else None,
                "geometry_short": sum(1 for i in acquired if i["geometry"] == "short"), "geometry_long": sum(1 for i in acquired if i["geometry"] == "long"),
                "mean_delay_spread": statistics.fmean(spreads) if spreads else None,
                "reanchored": sum(1 for i in acquired if i["reanchored"]) if any(i["reanchored"] is not None for i in acquired) else None,
                "bursts_with_adopted_iterative_pass": sum(1 for i in acquired if i["iterative_passes"]) if any(i["iterative_passes"] is not None for i in acquired) else None,
                "adopted_iterative_passes": sum(i["iterative_passes"] for i in acquired if i["iterative_passes"]) if any(i["iterative_passes"] is not None for i in acquired) else None}
    return result


def paired(rows: list[dict], pairs) -> dict:
    """{cell: {"A|B": counts}}: exact in both / A only / B only / neither, over all bursts and over the bursts acquired in both arms."""
    by_key: dict = defaultdict(dict)
    for row in rows:
        by_key[(row["cell"], row["seed"])][row["arm"]] = row
    result: dict = defaultdict(dict)
    for (cell, _seed), arms in sorted(by_key.items()):
        for a, b in pairs:
            if a in arms and b in arms:
                entry = result[cell].setdefault(f"{a}|{b}", {"both": 0, "a_only": 0, "b_only": 0, "neither": 0, "acquired_both": 0, "a_only_acq": 0, "b_only_acq": 0})
                ea, eb = arms[a]["exact"], arms[b]["exact"]
                entry["both" if ea and eb else "a_only" if ea else "b_only" if eb else "neither"] += 1
                if arms[a]["outcome"] not in ACQUISITION_FAILURES and arms[b]["outcome"] not in ACQUISITION_FAILURES:
                    entry["acquired_both"] += 1
                    entry["a_only_acq"] += 1 if ea and not eb else 0
                    entry["b_only_acq"] += 1 if eb and not ea else 0
    for cell in result.values():
        for entry in cell.values():
            entry["sign_test_p"] = sign_test(entry["a_only"], entry["b_only"])
    return result


def fmt(value, spec: str) -> str:
    return "-" if value is None else format(value, spec)


def markdown(stats: dict, pairs: dict, provenance: dict, requested) -> str:
    out = ["# Equalizer compare: adaptive DFE, CIR-MMSE, genie, product", ""]
    out.append(f"- spec `{provenance.get('name')}` sha256 `{str(provenance.get('spec_sha256'))[:16]}...`, started {provenance.get('started_utc')}, {provenance.get('wall_seconds')} s, jobs {provenance.get('jobs')}")
    out.append(f"- host: {provenance.get('host', {}).get('platform')}, python {provenance.get('host', {}).get('python')}")
    for role, tool in sorted(provenance.get("tools", {}).items()):
        out.append(f"- tool {role}: `{tool['sha256'][:16]}...`")
    out += ["", "Acquisition failures (no burst, mode unrecognized, wrong mode) are counted apart from decode outcomes; exact/acq is over acquired bursts. ser = pre-FEC symbol errors / symbols.", ""]
    header = "| arm | N | acq. fail | decode err | exact | exact/acq | bit errors | cond. BER | ser | median ser | ser >= 0.5 | short/long | mean spread | re-anchored | bursts with adopted re-encode pass (passes) |"
    for cell in sorted(stats, key=lambda c: (-int(re.match(r"\d+", c).group()), c)):
        out += [f"## {cell}", "", header, "|" + "---|" * 15]
        for arm in arm_order(stats[cell]):
            s = stats[cell].get(arm)
            if not s:
                continue
            failures = ", ".join(f"{k} {v}" for k, v in s["acquisition_failures"].items()) or "0"
            passes = "-" if s["bursts_with_adopted_iterative_pass"] is None else f"{s['bursts_with_adopted_iterative_pass']} ({s['adopted_iterative_passes']})"
            out.append(f"| {arm} | {s['bursts']} | {failures} | {s['decode_errors']} | {s['exact']} | {fmt(s['exact_of_acquired'], '.3f')} | {s['bit_errors']} | {fmt(s['conditional_ber'], '.2e')} | "
                       f"{fmt(s['symbol_error_rate'], '.4f')} | {fmt(s['median_burst_ser'], '.4f')} | {fmt(s['bursts_ser_at_least_half'], 'd')} | {s['geometry_short']}/{s['geometry_long']} | "
                       f"{fmt(s['mean_delay_spread'], '.2f')} | {fmt(s['reanchored'], 'd')} | {passes} |")
        out.append("")
    out += ["## Paired exact counts (same burst, two arms)", "", "A only = exact in A but not in B; sign p = two-sided exact sign test on the discordant bursts.", "",
            "| cell | A | B | both | A only | B only | neither | sign p | A only (acq. both) | B only (acq. both) |", "|" + "---|" * 10]
    for cell in sorted(pairs, key=lambda c: (-int(re.match(r"\d+", c).group()), c)):
        for a, b in requested:
            e = pairs[cell].get(f"{a}|{b}")
            if e:
                out.append(f"| {cell} | {a} | {b} | {e['both']} | {e['a_only']} | {e['b_only']} | {e['neither']} | {e['sign_test_p']:.3g} | {e['a_only_acq']} | {e['b_only_acq']} |")
    out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--pairs", default=None, help="comma-separated A:B pairs for the paired table (default: the pairs of the first campaign, those whose arms are present)")
    a = ap.parse_args(argv)
    requested = tuple(tuple(pair.split(":")) for pair in a.pairs.split(",")) if a.pairs else REQUESTED_PAIRS
    out_dir = a.out or a.run_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = json.loads((a.run_dir / "summary.json").read_text(encoding="utf-8"))
    provenance = {k: summary.get(k) for k in ("name", "spec_sha256", "started_utc", "wall_seconds", "jobs", "host", "tools", "exit_code")}
    rows = load(a.run_dir)
    stats = cell_arm_stats(rows)
    pair_counts = paired(rows, requested)
    (out_dir / "equalizer-compare-report.md").write_text(markdown(stats, pair_counts, provenance, requested), encoding="utf-8", newline="\n")
    (out_dir / "equalizer-compare-report.json").write_text(json.dumps({"provenance": provenance, "cells": stats, "pairs": pair_counts}, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    with (out_dir / "per-burst.csv").open("w", encoding="utf-8", newline="") as sink:
        writer = csv.DictWriter(sink, fieldnames=list(rows[0]), lineterminator="\n") if rows else None
        if writer:
            writer.writeheader()
            writer.writerows(rows)
    print(f"{len(rows)} burst/arm rows, {len(stats)} cells -> {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
