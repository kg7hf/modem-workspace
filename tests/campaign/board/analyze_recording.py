#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Stall check for a recorded board run: is the captured stream continuous, and did a capture gap lose audio? Standard library only; for the bench PC that has the recording.

usage: analyze_recording.py --run RUNDIR --cards CARDDIR [--recording RUNDIR/recording.wav] [--out RUNDIR/recording-analysis] [--only continuity|gaps]
RUNDIR is a board battery run folder: blocks.jsonl (the board's result blocks), recording.wav (the recording observer's output: modem_wasapi_capture_smoke.exe device seconds recording.wav),
smoke.out / smoke.err (the observer's stdout and stderr: its 'gap N at recorded frame F' lines and the gap-evidence / timestamp-jitter lines). CARDDIR holds the card files the playlist played.
Writes summary.json (schema campaign.summary/1, kind 'recording': cell recording-continuity has one record per item, cell recording-gaps one per gap or jitter event, so rollup.py can compare
runs) and summary.md. Exit code: 0 nothing lost or inserted anywhere, 1 a residual step, a slip inside an item or a lag change at an event, 2 infrastructure error (files, first card not found).
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.dont_write_bytecode = True

from lib import recording as rc, score, tools  # noqa: E402


def markdown(summary: dict) -> str:
    items, events, steps = summary["items"], summary["events"], summary["residual_steps"]
    located = [i for i in items if i["located"]]
    lines = [f"# Recording analysis: {summary['name']}", "",
             f"- {len(located)} of {len(items)} items located in the recording; residual (recorded start minus board schedule, frames) min {min((i['residual'] for i in located), default='n/a')} max {max((i['residual'] for i in located), default='n/a')}",
             f"- residual steps between consecutive located items: {len(steps)}" + ("" if not steps else " -> " + "; ".join(f"items {a}->{b}: {s:+d}" for a, b, s in steps)),
             f"- items where the lag at the end differs from the lag at the start (a loss or insertion inside the item): {[(i['item'], i['slip_inside']) for i in located if i['slip_inside']]}", ""]
    if not events:
        lines.append("No gap or jitter events were logged by the observer.")
    for e in events:
        where = "" if e.get("item") is None else f"item {e['item']} {e.get('label')} at {e['offset_s']} s into the card" + ("" if e.get("in_active_region") else " (silent part)") + "; "
        br = e.get("bracket")
        lines.append(f"- {e['kind']} {e['n']} at recorded frame {e['frame']}, {e['timing_gap']} frames: {where}{e['verdict']}"
                     + (f"; net residual step between the starts of items {br['before']} and {br['after']}: {br['net_step']:+d}" if br else "; nothing brackets it (before the first item or after the last)"))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", type=Path, required=True)
    ap.add_argument("--cards", type=Path, required=True)
    ap.add_argument("--recording", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--only", choices=("continuity", "gaps"), default=None)
    a = ap.parse_args(argv)
    started = datetime.datetime.now(datetime.timezone.utc)
    t0 = time.monotonic()
    out = a.out or a.run / "recording-analysis"
    try:
        rec = rc.read_recording(a.recording or a.run / "recording.wav")
        blocks = rc.read_journal(a.run)
        items = rc.continuity(rec, blocks, a.cards)
        out_text = (a.run / "smoke.out").read_text(encoding="utf-8", errors="replace") if (a.run / "smoke.out").exists() else ""
        err_text = (a.run / "smoke.err").read_text(encoding="utf-8", errors="replace") if (a.run / "smoke.err").exists() else ""
        events = [dict(rc.align_event(rec, items, a.cards, e), bracket=rc.bracket(items, e)) for e in rc.parse_events(out_text, err_text)]
    except (rc.RecordingError, OSError, KeyError, ValueError) as error:
        print(f"recording analysis error: {error}", file=sys.stderr)
        return 2
    steps = rc.residual_steps(items)
    records = rc.summary_records(items, events)
    if a.only == "continuity":
        records = [r for r in records if r["cell"] == "recording-continuity"]
        events = []
    elif a.only == "gaps":
        records = [r for r in records if r["cell"] == "recording-gaps"]
    problems = (bool(steps) or any(not i["located"] for i in items) or any(i["slip_inside"] for i in items if i["located"]) or any(e.get("slip") for e in events)
                or any((e.get("bracket") or {}).get("net_step") for e in events))
    name = a.run.name
    summary = {"schema": "campaign.summary/1", "kind": "recording", "name": name, "spec_sha256": "n/a", "started_utc": started.isoformat(timespec="seconds"), "wall_seconds": round(time.monotonic() - t0, 1), "jobs": 1,
               "host": tools.host_record(), "tools": {}, "cells": score.aggregate(records), "gates": {"mode": "record", "results": [], "failed": [], "passed": True}, "bursts": records, "infrastructure_errors": 0,
               "exit_code": 1 if problems else 0, "items": items, "events": events, "residual_steps": steps}
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    (out / "summary.md").write_text(markdown(summary), encoding="utf-8")
    located = sum(1 for i in items if i["located"])
    print(f"{located}/{len(items)} items located, {len(steps)} residual step(s), {len(events)} event(s); {'PROBLEMS FOUND' if problems else 'nothing lost or inserted'}; {out / 'summary.md'}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
