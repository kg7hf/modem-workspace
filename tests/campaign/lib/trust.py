# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Trust gate logic: compare a candidate toolchain (for example the Linux build) with a recorded reference (the Windows snapshot tools), burst by burst. Stdlib only.

The reference file (campaign.trustref/1) lists bursts by (cell id, seed) with the render sha256 and, per decoder, the outcome the reference tools gave. A candidate run re-renders and
re-decodes those bursts with its own tools and the two are compared:
  channel  : the candidate's render is byte-identical to the reference render (sha256);
  decoder  : the decoder outcome (exact flag, bit errors, bytes delivered, run-on bytes) is the same.
Differences are recorded, never hidden: the verdict says how many bursts differ in which respect.

The gate proves the toolchain (owner decision, 2026-11-14, option A): renders byte-identical, golden renders included, and no infrastructure error is the hard gate
(`toolchain_identical`, the exit code of trust_gate.py). A decoder outcome that differs from the reference on an identical render is DRIFT: the decoder changed since the
reference core. It is reported burst by burst, better or worse, and a worse burst is flagged for review; it no longer rejects a measurement. `identical` keeps its first meaning
(renders and every decode the same) so retained gate records still replay byte for byte; `accepted()` reads the verdict a record was made with.
"""
from __future__ import annotations

REFERENCE_SCHEMA = "campaign.trustref/1"
OUTCOME_FIELDS = ("exact", "bit_errors", "bytes", "extra_bytes")


class TrustError(ValueError):
    pass


def validate_reference(reference: dict, spec: dict) -> list[dict]:
    if reference.get("schema") != REFERENCE_SCHEMA:
        raise TrustError(f"reference schema must be {REFERENCE_SCHEMA!r}")
    bursts = reference.get("bursts")
    if not isinstance(bursts, list) or not bursts:
        raise TrustError("the reference needs a non-empty bursts list")
    cells = {cell["id"] for cell in spec["cells"]}
    decoders = {decoder["name"] for decoder in spec["decoders"]}
    for burst in bursts:
        if burst.get("cell") not in cells:
            raise TrustError(f"reference burst names cell {burst.get('cell')!r}, which the spec does not have")
        if not isinstance(burst.get("seed"), int) or not isinstance(burst.get("render_sha256"), str):
            raise TrustError("each reference burst needs an integer seed and a render_sha256")
        for name, outcome in burst.get("decoders", {}).items():
            if name not in decoders:
                raise TrustError(f"reference burst {burst['cell']}/{burst['seed']} names decoder {name!r}, which the spec does not have")
            missing = [field for field in OUTCOME_FIELDS if field not in outcome]
            if missing:
                raise TrustError(f"reference burst {burst['cell']}/{burst['seed']} decoder {name}: missing {missing}")
    return bursts


def compare_burst(reference: dict, records: list[dict]) -> dict:
    """reference: one entry of the reference bursts; records: the candidate's decode records of the same burst (one per decoder, as burst_task returns)."""
    by_decoder = {record["decoder"]: record for record in records}
    render_sha = next((record.get("render_sha256") for record in records if record.get("render_sha256")), None)
    error = next((record["error"] for record in records if record.get("error")), None)
    row = {"cell": reference["cell"], "seed": reference["seed"], "golden": bool(reference.get("golden")), "reference_render_sha256": reference["render_sha256"], "render_sha256": render_sha,
           "render_match": render_sha == reference["render_sha256"], "decoders": {}, "error": error}
    for name, expected in reference.get("decoders", {}).items():
        got = by_decoder.get(name)
        outcome = None if got is None else {field: got.get(field) for field in OUTCOME_FIELDS}
        differences = [field for field in OUTCOME_FIELDS if outcome is None or outcome[field] != expected[field]]
        row["decoders"][name] = {"reference": {field: expected[field] for field in OUTCOME_FIELDS}, "candidate": outcome, "match": not differences, "differences": differences}
    return row


def verdict(rows: list[dict]) -> dict:
    n = len(rows)
    render_ok = sum(1 for row in rows if row["render_match"])
    golden = [row for row in rows if row["golden"]]
    golden_ok = sum(1 for row in golden if row["render_match"])
    decodes = [(row, name, item) for row in rows for name, item in row["decoders"].items()]
    decode_ok = sum(1 for _, _, item in decodes if item["match"])
    decode_ok_same_render = sum(1 for row, _, item in decodes if item["match"] and row["render_match"])
    same_render = sum(1 for row, _, _ in decodes if row["render_match"])
    errors = sum(1 for row in rows if row["error"])
    identical = errors == 0 and render_ok == n and decode_ok == len(decodes)
    changes = drift(rows)
    return {"bursts": n, "renders_identical": render_ok, "golden_total": len(golden), "golden_identical": golden_ok, "decodes": len(decodes), "decodes_identical": decode_ok,
            "decodes_identical_on_identical_render": decode_ok_same_render, "decodes_on_identical_render": same_render, "infrastructure_errors": errors, "identical": identical,
            "toolchain_identical": errors == 0 and render_ok == n and golden_ok == len(golden),
            "drift": {"changed": len(changes), "better": sum(c["direction"] == "better" for c in changes), "worse": sum(c["direction"] == "worse" for c in changes),
                      "bursts": changes}}


LEGACY_FIELDS = ("bursts", "renders_identical", "golden_total", "golden_identical", "decodes", "decodes_identical", "decodes_identical_on_identical_render",
                 "decodes_on_identical_render", "infrastructure_errors", "identical")


def direction(reference: dict, candidate: dict | None) -> str:
    """better: exact now and not in the reference, or fewer bit errors with neither exact; worse: the reverse, or no candidate outcome; changed: other fields only."""
    if candidate is None:
        return "worse"
    if candidate["exact"] != reference["exact"]:
        return "better" if candidate["exact"] else "worse"
    if not candidate["exact"] and candidate["bit_errors"] != reference["bit_errors"]:
        return "better" if (candidate["bit_errors"] or 0) < (reference["bit_errors"] or 0) else "worse"
    return "changed"


def drift(rows: list[dict]) -> list[dict]:
    """Every decoder outcome that differs from the reference on a render that is identical: the decoder changed since the reference core.

    50K view: the trust gate now checks the toolchain only; a decode that moved is shown here instead of rejecting the night.
    Detailed view: on an identical render the input is the same, so a different outcome comes from the decoder; each one names cell, seed, decoder, direction (better,
    worse, changed) and both outcomes. A different render is a toolchain failure and is not drift.
    5th-grade view: the same test paper was graded again by a new teacher; we list every answer that changed and whether it got better or worse."""
    changes = []
    for row in rows:
        if not row["render_match"] or row["error"]:
            continue
        for name, item in sorted(row["decoders"].items()):
            if not item["match"]:
                changes.append({"cell": row["cell"], "seed": row["seed"], "decoder": name, "direction": direction(item["reference"], item["candidate"]),
                                "reference": item["reference"], "candidate": item["candidate"]})
    return changes


def accepted(summary: dict) -> bool:
    """The gate's answer as its record was made: `toolchain_identical` where present, else the first gate's `identical` (retained records keep their original verdict)."""
    return summary["toolchain_identical"] if "toolchain_identical" in summary else summary["identical"]


def drift_note(summary: dict) -> str:
    """One line for summaries and receipts; a worse burst is always named for review."""
    changes = summary.get("drift")
    if not changes or not changes["changed"]:
        return "no decoder drift"
    note = f"decoder drift on {changes['changed']} outcomes ({changes['better']} better, {changes['worse']} worse)"
    worse = [f"{c['cell']}/{c['seed']} {c['decoder']}" for c in changes["bursts"] if c["direction"] == "worse"]
    return note + ("; REVIEW worse: " + ", ".join(worse[:8]) + (" ..." if len(worse) > 8 else "") if worse else "")


def unreferenced_decoders(reference: dict, spec: dict) -> list[str]:
    """The spec's decoders that no reference burst names: they are decoded but never compared (the live receiver, until its own reference exists; making that
    reference from the first green trust run is a release step, docs/testing/ci-golden-data.md)."""
    named = {name for burst in reference.get("bursts", []) for name in burst.get("decoders", {})}
    return [decoder["name"] for decoder in spec["decoders"] if decoder["name"] not in named]


def markdown(name: str, summary: dict, rows: list[dict], unreferenced: list[str] | None = None) -> str:
    v = summary
    lines = [f"# Trust gate: {name}", "",
             f"- channel: {v['renders_identical']}/{v['bursts']} renders byte-identical to the reference (golden: {v['golden_identical']}/{v['golden_total']})",
             f"- decoder: {v['decodes_identical']}/{v['decodes']} outcomes identical (exact flag, bit errors, bytes, run-on bytes); {v['decodes_identical_on_identical_render']}/{v['decodes_on_identical_render']} on renders that are identical",
             f"- infrastructure errors: {v['infrastructure_errors']}",
             f"- toolchain: {'IDENTICAL' if accepted(v) else 'DIFFERENT'} (the gate: renders and goldens byte-identical, no infrastructure error)",
             f"- decoder: {drift_note(v)}",
             f"- verdict: {'IDENTICAL' if v['identical'] else 'DIFFERENCES RECORDED'}",
             *[f"- {decoder}: no trust reference yet (decoded, not compared)" for decoder in unreferenced or []], "",
             "| cell | seed | golden | render | decoder | reference | candidate | differs in |", "|---|---|---|---|---|---|---|---|"]
    for row in rows:
        for name, item in row["decoders"].items():
            ref, got = item["reference"], item["candidate"]
            fmt = lambda o: "-" if o is None else f"exact={o['exact']} errs={o['bit_errors']} bytes={o['bytes']} runon={o['extra_bytes']}"
            lines.append(f"| {row['cell']} | {row['seed']} | {'yes' if row['golden'] else ''} | {'same' if row['render_match'] else 'DIFFERENT'} | {name} | {fmt(ref)} | {fmt(got)} | {', '.join(item['differences']) or '-'} |")
        if row["error"]:
            lines.append(f"| {row['cell']} | {row['seed']} | | | | | ERROR {row['error']} | |")
    return "\n".join(lines) + "\n"
