#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Windowed versus whole-burst: on which stored renders does the terminal's windowed turbo miss where the whole-burst turbo is exact?

Joins a run_file_smoke.py run (the terminal host playing the cards through the file source, no cut) with a run_whole_burst.py run of the same cards, by case id, and reports per rate how many
cards are exact in both, missed only by the terminal, missed only by the whole-burst turbo, or missed by both. The cards the terminal alone misses are the fixture set for the windowed-turbo
weakness (a final window that starts from a collapsed carry seed, for example S60011); --misses-json writes their ids.

usage: compare_windowed.py --windowed SMOKE_RUNDIR --build BUILD_ID --whole WHOLE_RUNDIR [--out report.md] [--misses-json misses.json]
Exit: 0 done, 2 setup error (missing run, build or card present in only one run).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PAYLOAD_BYTES = 512


def load_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def whole_exact(row: dict, key: str = "whole_on") -> bool:
    result = row.get(key)
    return bool(result) and result.get("status") == "ok" and result["bit_errors"] == 0 and result["bytes"] == PAYLOAD_BYTES


def compare(windowed: dict[str, dict], whole: dict[str, dict]) -> dict:
    """windowed: case id -> smoke row for one build; whole: case id -> whole-burst row. Raises KeyError text when the card sets differ."""
    if set(windowed) != set(whole):
        only_w, only_b = sorted(set(windowed) - set(whole)), sorted(set(whole) - set(windowed))
        raise KeyError(f"the runs do not cover the same cards: only windowed {only_w[:5]}, only whole-burst {only_b[:5]}")
    classes = {"both_exact": [], "terminal_only_misses": [], "whole_only_misses": [], "both_miss": []}
    for card in sorted(windowed):
        w_ok, b_ok = bool(windowed[card].get("exact")), whole_exact(whole[card])
        classes["both_exact" if w_ok and b_ok else "terminal_only_misses" if b_ok else "whole_only_misses" if w_ok else "both_miss"].append(card)
    return classes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--windowed", type=Path, required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--whole", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--misses-json", type=Path)
    args = parser.parse_args(argv)
    try:
        windowed = {row["case"]: row for row in load_rows(args.windowed / "cases.jsonl") if row["build"] == args.build and "error" not in row}
        whole = {row["id"]: row for row in load_rows(args.whole / "cases.jsonl")}
        if not windowed:
            raise KeyError(f"build {args.build} has no rows in {args.windowed}")
        classes = compare(windowed, whole)
    except (OSError, KeyError, ValueError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    lines = [f"# Windowed (terminal {args.build}) versus whole-burst turbo", "", f"{len(windowed)} cards from {args.windowed.name} and {args.whole.name}.", "",
             "| rate | cards | exact in both | terminal misses, whole-burst exact | whole-burst misses, terminal exact | both miss |", "|---|---|---|---|---|---|"]
    for letter, label in (("S", "600S"), ("L", "600L")):
        cards = [c for c in windowed if c.startswith(letter)]
        if cards:
            count = {name: sum(1 for c in ids if c.startswith(letter)) for name, ids in classes.items()}
            lines.append(f"| {label} | {len(cards)} | {count['both_exact']} | {count['terminal_only_misses']} | {count['whole_only_misses']} | {count['both_miss']} |")
    lines += ["", "| card | class | terminal bytes / byte errors | whole-burst turbo bit errors | whole-burst walk bit errors | product streaming bit errors |", "|---|---|---|---|---|---|"]

    def figure(result: dict | None) -> str:
        return "-" if result is None else ("fail" if result.get("status") == "fail" else str(result["bit_errors"]))

    for name in ("terminal_only_misses", "whole_only_misses", "both_miss"):
        for card in classes[name]:
            w, b = windowed[card], whole[card]
            lines.append(f"| {card} | {name} | {w['bytes']} / {w['byte_errors']} | {figure(b.get('whole_on'))} | {figure(b.get('whole_off'))} | {'-' if not b.get('reference') else b['reference']['bit_errors']} |")
    text = "\n".join(lines) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    if args.misses_json:
        args.misses_json.write_text(json.dumps(classes, indent=2) + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
