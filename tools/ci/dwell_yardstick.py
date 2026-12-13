#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The dwell yardstick: the accelerated offline replays of the retained one-hour recordings, compared with a recorded reference. Standard library only.

The distributed battery's dwell lanes replay each retained capture whole and judge it against the RUNBOOK 5.2 policy; a report (`combined.json`) holds one result per mode:engine
lane under `continuous.results`. That policy answers "does this dwell pass"; this tool answers "is it worse than the run we accepted". The compliance nightly runs one job per
dwell and judges each on its own runner (`compare --red-unless-ok` on that lane's report); nothing is carried between jobs. Two subcommands:

  record       write the reference (tests/continuous/dwell-yardstick.json) from the combined.json of an accepted `continuous=all` run
  compare      judge the combined.json of another run (or of one dwell lane) against it, write a report; optionally post `compliance/dwells` or exit red unless it is a success

Rules (set with the owner's delegate, 2026-10-19):
  SISO job, exact in the record      zero tolerance: any bit error, a lost EOM or any failed check is WORSE (like the matrix yardstick)
  SISO job, not exact in the record  the bit errors must not exceed the recorded ones
  adaptive job                       only the RUNBOOK checks decide (lock, complete stream, all 751 blocks, max bad frames at most 95) plus: the maximum bad-frame count may rise by
                                     at most 10 over the record; BER is informational (it is not the acceptance output) and is reported, never judged
  peak memory and wall time          notes only (above 125 % and 200 % of the record)
A dwell that did not run, a battery that did not complete, or a report that cannot be read is NOT MEASURED (error), never a quiet pass.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

SCHEMA = "continuous-dwells.yardstick/1"
CONTEXT = "compliance/dwells"
BAD_FRAME_ALLOWANCE = 10
MEMORY_NOTE_RATIO = 1.25
WALL_NOTE_RATIO = 2.0
FAILED_DWELL_PROBLEM = "continuous dwell failed or needs review"     # the battery's own wording for a dwell that ran but did not pass; any other problem is a battery that did not complete
NL = chr(10)


class ReportError(ValueError):
    """The report cannot be judged: the comparison is NOT MEASURED."""


def key_of(result: dict) -> str:
    return f"{result['mode']}:{result['engine']}"


def number(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def row_of(result: dict) -> dict:
    """The compact record of one dwell: what the comparison judges, plus the informational figures."""
    stream, burst = result.get("stream_summary") or {}, result.get("burst_summary") or {}
    return {"mode": result["mode"], "engine": result["engine"], "status": result["status"], "checks": dict(sorted(result["checks"].items())), "exact": bool(result["exact"]),
            "eom": bool(result["eom"]), "bit_errors": number(result["bit_errors"]), "compared_bits": number(result["compared_bits"]), "ber": result["ber"],
            "ber_informational": bool(result.get("ber_informational")), "max_bad_frames": number(stream.get("max_bad_frames")), "loss_of_lock": number(stream.get("loss_of_lock")),
            "stream_blocks": number(burst.get("stream_blocks")), "peak_memory_mib": round(float(result["peak_memory_mib"]), 1), "wall_seconds": round(float(result["wall_seconds"]), 1),
            "input_audio_seconds": result.get("input_audio_seconds"), "warnings": list(result.get("warnings") or [])}


def load_report(path: Path) -> dict:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ReportError(f"the battery report {path.name} cannot be read: {error}") from error
    if not isinstance(report, dict) or report.get("schema") != "distributed-battery.report/1":
        raise ReportError("not a distributed battery report (schema distributed-battery.report/1)")
    return report


def results_of(report: dict) -> list[dict]:
    continuous = report.get("continuous") or {}
    results = continuous.get("results")
    if not isinstance(results, list) or not results:
        raise ReportError("the report has no continuous dwell results (was `continuous` empty, or did the battery not complete?)")
    return results


def record(report: dict, allow_failing: bool = False) -> dict:
    """The reference file from an accepted run: every dwell of the run, which must have passed."""
    results = results_of(report)
    if not allow_failing and (report.get("status") != "passed" or any(r["status"] != "passed" for r in results)):
        raise ReportError("a reference is recorded from a run that passed (every dwell passed); this one did not")
    keys = [key_of(r) for r in results]
    if len(set(keys)) != len(keys):
        raise ReportError("a dwell appears twice in the report")
    first = results[0]
    return {"schema": SCHEMA, "core_sha": report["core_sha"], "terminal_sha": report.get("terminal_sha", ""), "catalog_sha256": first.get("catalog_sha256", ""),
            "decoder_sha256": first.get("decoder_sha256", ""), "rows": {key_of(r): row_of(r) for r in sorted(results, key=key_of)}}


def judge(y: dict, r: dict) -> tuple[list[str], list[str], list[str]]:
    """(reasons it is worse, reasons it is better, notes) for one dwell against its record."""
    worse: list[str] = []
    better: list[str] = []
    notes: list[str] = []
    now = row_of(r)
    failed = sorted(name for name, ok in now["checks"].items() if not ok)
    if now["status"] != "passed" or failed:
        worse.append(f"status {now['status']}" + (f", checks failed: {', '.join(failed)}" if failed else ""))
    if now["engine"] == "siso":
        if y["exact"]:
            if now["bit_errors"] or not now["exact"]:
                worse.append(f"{now['bit_errors']} bit errors in a dwell that was exact in the record")
            if not now["eom"]:
                worse.append("EOM lost")
        else:
            if now["bit_errors"] > y["bit_errors"]:
                worse.append(f"bit errors {y['bit_errors']} -> {now['bit_errors']}")
            elif now["bit_errors"] < y["bit_errors"]:
                better.append(f"bit errors {y['bit_errors']} -> {now['bit_errors']}")
    else:
        if now["max_bad_frames"] > y["max_bad_frames"] + BAD_FRAME_ALLOWANCE:
            worse.append(f"max bad frames {y['max_bad_frames']} -> {now['max_bad_frames']} (allowed +{BAD_FRAME_ALLOWANCE})")
        elif now["max_bad_frames"] < y["max_bad_frames"]:
            better.append(f"max bad frames {y['max_bad_frames']} -> {now['max_bad_frames']}")
        if now["ber"] != y["ber"]:
            notes.append(f"BER {y['ber']:.3g} -> {now['ber']:.3g} (informational for adaptive)")
    if now["stream_blocks"] != y["stream_blocks"]:
        worse.append(f"stream blocks {y['stream_blocks']} -> {now['stream_blocks']}")
    if now["peak_memory_mib"] > MEMORY_NOTE_RATIO * y["peak_memory_mib"]:
        notes.append(f"peak memory {y['peak_memory_mib']:.0f} -> {now['peak_memory_mib']:.0f} MiB")
    if now["wall_seconds"] > WALL_NOTE_RATIO * y["wall_seconds"]:
        notes.append(f"wall {y['wall_seconds']:.0f} -> {now['wall_seconds']:.0f} s")
    new_warnings = sorted(set(now["warnings"]) - set(y["warnings"]))
    if new_warnings:
        notes.append("new review warning: " + "; ".join(new_warnings))
    return worse, better, notes


def compare(report: dict, reference: dict, complete: bool = False) -> dict:
    """Judge a battery report against the reference. `complete`: every recorded dwell must be in the report (the weekly full run); otherwise a subset run is judged on what it ran."""
    if reference.get("schema") != SCHEMA:
        raise ReportError(f"the reference file is not {SCHEMA}")
    results = results_of(report)
    result = {"state": "success", "headline": "", "rows": [], "worse": [], "better": [], "notes": [], "core_sha": report["core_sha"]}
    stray = [p for p in report.get("problems") or [] if FAILED_DWELL_PROBLEM not in p]
    if stray:
        result.update(state="error", headline=f"NOT MEASURED: the battery did not complete ({stray[0][:80]})")
        return result
    keys = [key_of(r) for r in results]
    if len(set(keys)) != len(keys):
        raise ReportError("a dwell appears twice in the report")
    unknown = [k for k in keys if k not in reference["rows"]]
    missing = sorted(set(reference["rows"]) - set(keys))
    if unknown:
        result["notes"].append("no record for " + ", ".join(sorted(unknown)) + " (a reviewed pull request adds it)")
    if missing and complete:
        result.update(state="error", headline=f"NOT MEASURED: dwells missing from the run: {', '.join(missing)}")
        return result
    if missing:
        result["notes"].append("not run this time: " + ", ".join(missing))
    for r in sorted(results, key=key_of):
        key = key_of(r)
        if key not in reference["rows"]:
            continue
        worse, better, notes = judge(reference["rows"][key], r)
        entry = {"dwell": key, "record": reference["rows"][key], "now": row_of(r), "worse": worse, "better": better, "notes": notes}
        result["rows"].append(entry)
        (result["worse"] if worse else result["better"] if better else []).append(entry)
        result["notes"] += [f"{key}: {n}" for n in notes]
    if not result["rows"]:
        result.update(state="error", headline="NOT MEASURED: no dwell of the run is in the record")
    elif result["worse"]:
        first = result["worse"][0]
        result.update(state="failure", headline=f"WORSE: {len(result['worse'])} dwells, e.g. {first['dwell']}: {first['worse'][0]}")
    else:
        result["headline"] = f"OK: {len(result['rows'])} dwells = record" + (f"; better: {len(result['better'])}" if result["better"] else "")
    return result


def summary_markdown(comparison: dict) -> str:
    lines = [f"# Dwells: {comparison['headline']}", "", f"core `{comparison['core_sha'][:12]}`", ""]
    lines += [f"- {note}" for note in comparison["notes"]]
    if comparison["rows"]:
        lines += ["", "| dwell | status | bit errors rec/now | max bad frames rec/now | BER rec/now | peak MiB rec/now | wall s rec/now | verdict |", "|---|---|---|---|---|---|---|---|"]
        for e in comparison["rows"]:
            y, n = e["record"], e["now"]
            verdict = "; ".join(e["worse"]) or ("better: " + "; ".join(e["better"]) if e["better"] else "=")
            lines.append(f"| {e['dwell']} | {n['status']} | {y['bit_errors']}/{n['bit_errors']} | {y['max_bad_frames']}/{n['max_bad_frames']} | {y['ber']:.2e}/{n['ber']:.2e} | "
                         f"{y['peak_memory_mib']:.0f}/{n['peak_memory_mib']:.0f} | {y['wall_seconds']:.0f}/{n['wall_seconds']:.0f} | {verdict} |")
    return NL.join(lines) + NL


def status_description(headline: str) -> str:
    return f"dwells: {headline}"[:140]


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------- command line

def merge_reports(reports: list[dict]) -> dict:
    """Combine individually judged dwell reports; they must have measured the same revisions."""
    if len({(r["core_sha"], r.get("terminal_sha", "")) for r in reports}) != 1:
        raise ReportError("the reports measured different revisions")
    merged = dict(reports[0], status="passed" if all(r.get("status") == "passed" for r in reports) else "failed")
    merged["continuous"] = {"results": [result for r in reports for result in results_of(r)]}
    return merged


def cmd_record(args) -> int:
    reference = record(merge_reports([load_report(path) for path in args.report]), args.allow_failing)
    args.out.write_text(json.dumps(reference, indent=1) + NL, encoding="utf-8")
    print(f"recorded {len(reference['rows'])} dwells from core {reference['core_sha'][:7]} into {args.out}")
    return 0


def summary_lines(args, lines: list[str]) -> None:
    if args.step_summary is not None:
        with args.step_summary.open("a", encoding="utf-8") as stream:
            stream.write(NL.join(["## Dwells", "", *lines, ""]))


def cmd_compare(args) -> int:
    if args.post:
        raise ReportError("status publishing is not part of the offline package")
    sha = ""
    posted = "no status posted"
    try:
        report = load_report(args.report)
        sha = report.get("core_sha", "")
        reference = json.loads(args.yardstick.read_text(encoding="utf-8"))
        selected = set(report.get("continuous_selected") or [])
        everything = bool(selected) and set(reference.get("rows") or {}) <= selected          # a continuous=all run: every recorded dwell was asked for, so every one must be there
        comparison = compare(report, reference, args.complete or (args.complete_when_all_selected and everything))
        text = summary_markdown(comparison)
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "comparison.json").write_text(json.dumps(comparison, indent=1) + NL, encoding="utf-8")
        (args.out / "summary.md").write_text(text, encoding="utf-8")
        if args.step_summary is not None:
            with args.step_summary.open("a", encoding="utf-8") as stream:
                stream.write(text)
        print(comparison["headline"])
        return 1 if args.red_unless_ok and comparison["state"] != "success" else 0
    except (ReportError, KeyError, OSError, ValueError) as error:
        message = " ".join(str(error).split()) or type(error).__name__
        print(f"dwells compare failed: {message}; {posted}", file=sys.stderr)
        summary_lines(args, ["- **the comparison could not be made: " + message + "**", f"- {posted}", "- this run is red on purpose"])
        return 2


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__.split(NL)[0])
    sub = top.add_subparsers(dest="command", required=True)
    r = sub.add_parser("record")
    r.add_argument("--report", type=Path, action="append", required=True,
                   help="combined.json of the accepted continuous run, or one per dwell job of an accepted nightly (repeat --report)")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--allow-failing", action="store_true")
    c = sub.add_parser("compare")
    c.add_argument("--report", type=Path, required=True)
    c.add_argument("--yardstick", type=Path, required=True)
    c.add_argument("--out", type=Path, required=True)
    c.add_argument("--complete", action="store_true", help="every recorded dwell must be in the run")
    c.add_argument("--complete-when-all-selected", action="store_true", help="--complete, but only when the run asked for every recorded dwell (the nightly's continuous=all)")
    c.add_argument("--post", action="store_true", help="post compliance/dwells on the core commit the run measured")
    c.add_argument("--url", default="")
    c.add_argument("--step-summary", type=Path)
    c.add_argument("--red-unless-ok", action="store_true", help="exit 1 when the comparison is not a success (a dwell job of the nightly is then red)")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return {"record": cmd_record, "compare": cmd_compare}[args.command](args)
    except (ReportError, OSError, ValueError, KeyError) as error:
        print(f"dwell yardstick {args.command} failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
