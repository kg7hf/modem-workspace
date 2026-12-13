# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Focused regression tests for campaign summary roll-up coverage reporting."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path


CAMPAIGN_ROOT = Path(__file__).resolve().parent / "campaign"
sys.path.insert(0, str(CAMPAIGN_ROOT))
import rollup  # noqa: E402


def summary(bursts: list[dict]) -> dict:
    grouped: dict[tuple[str, str], list[dict]] = {}
    for burst in bursts:
        grouped.setdefault((burst["cell"], burst["decoder"]), []).append(burst)
    cells = [{"cell": cell, "decoder": decoder, "exact": sum(bool(b["exact"]) for b in rows),
              "n": len(rows), "bit_errors": sum(b["bit_errors"] for b in rows)}
             for (cell, decoder), rows in grouped.items()]
    return {"schema": "campaign.summary/1", "bursts": bursts, "cells": cells}


def burst(cell: str, seed: int, exact: bool = True) -> dict:
    return {"cell": cell, "decoder": "d", "seed": seed, "exact": exact,
            "bit_errors": 0 if exact else 3, "missing_bytes": 0}


class RollupCoverageTests(unittest.TestCase):
    def test_missing_and_additional_bursts_are_reported_and_rendered(self):
        reference = summary([burst("c", 1), burst("c", 2)])
        candidate = summary([burst("c", 1), burst("c", 3)])

        result = rollup.compare([reference, candidate], ["ref", "candidate"])

        self.assertEqual(result["differences"], [])
        self.assertEqual({(item["kind"], item["seed"]) for item in result["coverage"]},
                         {("missing_burst", 2), ("additional_burst", 3)})
        report = rollup.render(result)
        self.assertIn("Coverage differences from the first column (2)", report)
        self.assertIn("missing burst c seed 2 d [candidate]", report)
        self.assertIn("additional burst c seed 3 d [candidate]", report)
        self.assertEqual(json.loads(json.dumps(result))["coverage"], result["coverage"])

    def test_missing_and_additional_cells_are_explicit(self):
        reference = summary([burst("ref-cell", 1)])
        candidate = summary([burst("new-cell", 1)])

        result = rollup.compare([reference, candidate], ["ref", "candidate"])

        self.assertEqual({(item["kind"], item["cell"]) for item in result["coverage"] if item["kind"].endswith("_cell")},
                         {("missing_cell", "ref-cell"), ("additional_cell", "new-cell")})
        report = rollup.render(result)
        self.assertIn("missing cell ref-cell d [candidate]", report)
        self.assertIn("additional cell new-cell d [candidate]", report)

    def test_burst_only_cell_is_still_covered(self):
        reference = summary([burst("c", 1)])
        candidate = summary([burst("c", 1)])
        candidate["cells"] = []

        result = rollup.compare([reference, candidate], ["ref", "candidate"])

        self.assertIn({"kind": "missing_cell", "cell": "c", "decoder": "d", "column": "candidate"}, result["coverage"])
        self.assertEqual(result["coverage"], [{"kind": "missing_cell", "cell": "c", "decoder": "d", "column": "candidate"}])


if __name__ == "__main__":
    unittest.main()
