# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Scoring helpers, stdlib only: bit errors against a known payload, Wilson intervals, per-cell aggregation."""
from __future__ import annotations

import math
from collections import OrderedDict


def bit_errors(expected: bytes, received: bytes) -> tuple[int, int, int]:
    """(bit errors over the compared bytes, compared bits, missing bytes). Bytes beyond the expected length are not compared (see extra_bytes)."""
    compared = min(len(expected), len(received))
    errors = sum(bin(expected[index] ^ received[index]).count("1") for index in range(compared))
    return errors, compared * 8, len(expected) - compared


def extra_bytes(expected: bytes, received: bytes) -> int:
    return max(0, len(received) - len(expected))


def wilson(successes: int, trials: int, z: float = 1.959964) -> tuple[float, float]:
    if trials == 0:
        return 0.0, 1.0
    p = successes / trials
    denominator = 1 + z * z / trials
    centre = (p + z * z / (2 * trials)) / denominator
    half = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def poisson_upper95(events: int) -> float:
    """One-sided 95 % upper limit on a Poisson mean given `events` observed (chi-square quantile / 2; 0 events gives -ln 0.05, the rule of three)."""
    if events == 0:
        return -math.log(0.05)
    low, high = float(events), float(events) + 10.0 * math.sqrt(events + 1.0) + 10.0

    def cdf(mean: float) -> float:   # P(X <= events) in log space, so a large mean does not underflow
        log_term = -mean
        log_total = log_term
        for i in range(1, events + 1):
            log_term += math.log(mean / i)
            larger, smaller = max(log_total, log_term), min(log_total, log_term)
            log_total = larger + math.log1p(math.exp(smaller - larger))
        return math.exp(log_total)
    for _ in range(200):
        middle = 0.5 * (low + high)
        if cdf(middle) > 0.05:
            low = middle
        else:
            high = middle
    return 0.5 * (low + high)


def table_verdict(ber: float | None, upper95: float | None, target: float) -> str:
    """The governed Table 10.1 reading (compliance pool.py): PASS when the conditional BER and its upper 95 % bound are within the target; PASS (unresolved) when only the BER is
    (too few bits to show it); FAIL otherwise. No acquired bits: NO DATA."""
    if ber is None or upper95 is None:
        return "NO DATA"
    if ber <= target and upper95 <= target:
        return "PASS"
    return "PASS (unresolved)" if ber <= target else "FAIL"


def aggregate(bursts: list[dict], targets: dict[str, float] | None = None) -> list[dict]:
    """Per (cell, decoder): N, exact count, Wilson 95 % interval, acquired and EOM counts, bit errors (all bursts, and conditional on acquisition with their bits), missing and extra
    bytes (run-on). The conditional BER (bit errors over compared bits of acquired bursts, the governed definition) and its Poisson upper 95 % bound are given for every cell;
    `targets` ({cell id: target BER}) adds the Table verdict for the cells it names."""
    groups: "OrderedDict[tuple[str, str], list[dict]]" = OrderedDict()
    for burst in bursts:
        groups.setdefault((burst["cell"], burst["decoder"]), []).append(burst)
    out = []
    for (cell, decoder), items in groups.items():
        n = len(items)
        exact = sum(1 for item in items if item["exact"])
        low, high = wilson(exact, n)
        acquired = [item for item in items if item.get("mode_ok")]
        errors = sum(item["bit_errors"] for item in acquired)
        bits = sum(item.get("compared_bits", 0) for item in acquired)
        ber = errors / bits if bits else None
        upper = poisson_upper95(errors) / bits if bits else None
        row = {"cell": cell, "decoder": decoder, "n": n, "exact": exact, "wilson_low": round(low, 4), "wilson_high": round(high, 4),
               "acquired": len(acquired), "eom": sum(1 for item in items if item.get("eom")),
               "bit_errors": sum(item["bit_errors"] for item in items), "missing_bytes": sum(item["missing_bytes"] for item in items),
               "extra_bytes": sum(item.get("extra_bytes", 0) for item in items), "errors": sum(1 for item in items if item.get("error")),
               "conditional_bit_errors": errors, "conditional_bits": bits, "ber": ber, "upper95_ber": upper}
        if targets and cell in targets:
            row["target_ber"] = targets[cell]
            row["verdict"] = table_verdict(ber, upper, targets[cell])
        out.append(row)
    return out


def evaluate_gates(cell_rows: list[dict], gates: list[dict], mode: str) -> dict:
    results = []
    for gate in gates:
        decoder = gate.get("decoder")
        rows = [row for row in cell_rows if row["cell"] == gate["cell"] and (decoder is None or row["decoder"] == decoder)]
        if not rows:
            results.append({"cell": gate["cell"], "decoder": decoder, "min_exact": gate["min_exact"], "exact": None, "passed": False, "reason": "no results for this cell"})
            continue
        for row in rows[:1] if decoder is None else rows:
            results.append({"cell": row["cell"], "decoder": row["decoder"], "min_exact": gate["min_exact"], "exact": row["exact"], "n": row["n"], "passed": row["exact"] >= gate["min_exact"]})
    failed = [result for result in results if not result["passed"]]
    return {"mode": mode, "results": results, "failed": failed, "passed": not failed}
