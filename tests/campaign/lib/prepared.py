# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Audit retained PREPARE/PLAY comparisons. No device access or subprocesses."""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
import hashlib
import io
import json
from pathlib import Path, PureWindowsPath
import re


class EvidenceError(ValueError):
    """An input cannot be interpreted as the declared evidence format."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def integer(value, name: str, minimum: int = 0) -> int:
    require(type(value) is int and value >= minimum, f"{name}: expected integer >= {minimum}")
    return value


def text(value, name: str) -> str:
    require(isinstance(value, str) and bool(value.strip()), f"{name}: expected nonempty text")
    return value


def unique(records, key: str, name: str) -> dict:
    require(isinstance(records, list) and bool(records), f"{name}: expected nonempty list")
    require(all(isinstance(r, dict) and key in r for r in records), f"{name}: missing {key}")
    result = {}
    for record in records:
        identity = record[key]
        require(isinstance(identity, (str, int)) and type(identity) is not bool,
                f"{name}: invalid {key}")
        require(identity not in result, f"{name}: duplicate {key} {identity}")
        result[identity] = record
    return result


def relative_path(root: Path, relative: str) -> Path:
    text(relative, "evidence path")
    path = Path(relative)
    require("\\" not in relative and not path.is_absolute()
            and not PureWindowsPath(relative).drive and ".." not in path.parts,
            f"unsafe evidence path: {relative}")
    resolved = (root / path).resolve()
    require(resolved.is_relative_to(root.resolve()), f"evidence path escapes root: {relative}")
    return resolved


class Evidence:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.hashes: dict[str, str] = {}

    def read(self, relative: str) -> str:
        path = relative_path(self.root, relative)
        require(path.stat().st_size <= 32 * 1024 * 1024, f"text evidence too large: {relative}")
        data = path.read_bytes()
        self.hashes[relative] = hashlib.sha256(data).hexdigest()
        return data.decode("utf-8-sig")

    def digest(self, relative: str) -> str:
        digest = hashlib.sha256()
        with relative_path(self.root, relative).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        self.hashes[relative] = digest.hexdigest()
        return digest.hexdigest()

    def json(self, relative: str):
        return json.loads(self.read(relative))

    def lines(self, relative: str) -> list:
        return [json.loads(line) for line in self.read(relative).splitlines() if line.strip()]


IDENTITY_FIELDS = ("fw_commit", "fw_dirty", "sample_rate_hz")
# Firmware before waveform-generator df7c0ae (2026-10-24) also reported a digest of its whole
# source tree; the public firmware retired it. A clean build is identified by its commit; a dirty
# build's commit does not say what ran, so it still needs the digest.
SOURCE_DIGEST = "source_manifest_sha256"
BLOCK_MATCH = ("label", "file", "route", "uac_play_file_frames", "uac_play_sent_frames",
               "uac_play_crc32_l", "uac_play_crc32_r", "end_cause", "engine_deadline_misses")
BLOCK_ZERO = ("uac_play_missed_intervals", "underruns", "player_error", "engine_error",
              "engine_deadline_misses")


def identity(evidence: Evidence, relative: str) -> dict:
    records = [r["info"] for r in evidence.lines(relative) if r.get("record") == "identity"]
    require(len(records) == 1, f"{relative}: expected exactly one board identity")
    info = records[0]
    require(re.fullmatch(r"[0-9a-f]{40}", info["fw_commit"]) is not None, "invalid firmware SHA")
    require(type(info["fw_dirty"]) is int and info["fw_dirty"] in (0, 1), "invalid firmware dirty flag")
    if SOURCE_DIGEST in info:
        require(re.fullmatch(r"[0-9a-f]{64}", info[SOURCE_DIGEST]) is not None, "invalid firmware source manifest digest")
    require(info["fw_dirty"] == 0 or SOURCE_DIGEST in info, "a dirty firmware build without a source digest cannot be identified")
    integer(info["sample_rate_hz"], "sample rate", 1)
    return {field: info[field] for field in (*IDENTITY_FIELDS, SOURCE_DIGEST, "board", "usb_serial", "usb_pid", "output") if field in info}


def audit(spec: dict, evidence: Evidence) -> dict:
    require(spec["schema"] == "prepared-comparison.spec/1", "unsupported comparison spec")
    text(spec["id"], "campaign id")
    cells = unique(spec["cells"], "id", "cells")
    for cell in cells.values():
        text(cell["id"], "cell id")
        text(cell["description"], "cell description")
    runs = unique(spec["runs"], "id", "runs")
    directories = [relative_path(evidence.root, r["directory"]) for r in runs.values()]
    require(len(set(directories)) == len(directories), "duplicate run directory")
    fmt = spec["format"]
    for key in ("sample_rate_hz", "usb_bits", "usb_channels", "payload_bytes"):
        integer(fmt[key], key, 1)
    cards = unique(evidence.json(spec["cards"]), "item", "cards")
    expected = unique(evidence.json(spec["expectations"])["items"], "item", "expectations")
    require(set(cards) == set(expected), "card and expectation item sets differ")
    groups = defaultdict(set)
    for item, card in cards.items():
        integer(item, "card item")
        integer(card["seed"], "card seed")
        integer(card["frames"], "card frames", 1)
        require(card["arm"] in ("A", "B") and card["cell"] in cells, "unknown arm/cell")
        text(card["file"], "card filename")
        group = f"{card['arm']}:{card['cell']}"
        require(card["seed"] not in groups[group], f"duplicate seed in {group}")
        groups[group].add(card["seed"])
        require(expected[item]["file"] == card["file"], "card/expectation filename mismatch")
        require(expected[item]["uac_play_file_frames"] == card["frames"]
                and expected[item]["uac_play_sent_frames"] == card["frames"], "card/expectation frame mismatch")
        require(expected[item]["label"] == f"{card['arm']}{card['cell']}_{card['seed']}",
                "card/expectation label mismatch")
    for cell in cells:
        require(groups[f"A:{cell}"] and groups[f"A:{cell}"] == groups[f"B:{cell}"],
                f"{cell}: A/B seed coverage differs or is empty")
    gates = spec.get("gates", {"mode": "record", "min_exact": {}})
    require(gates["mode"] in ("record", "enforce"), "invalid gates mode")
    for group, threshold in gates.get("min_exact", {}).items():
        require(group in groups, f"gate references unknown group: {group}")
        integer(threshold, f"{group} minimum exact")
        require(threshold <= len(groups[group]), f"{group}: gate exceeds group size")

    problems, gate_failures, warnings, reports = [], [], [], []
    failures = defaultdict(list)

    def check(passed: bool, context: str, message: str) -> bool:
        if not passed:
            problems.append({"context": context, "message": message})
        return passed

    for name, run in runs.items():
        text(name, "run id")
        directory = text(run["directory"], "run directory").rstrip("/")
        rows = list(csv.DictReader(io.StringIO(evidence.read(directory + "/items.csv"))))
        for row in rows:
            row["item"] = int(row["item"])
        rows_by_item = unique(rows, "item", f"{name} scores")
        blocks = unique([r["block"] for r in evidence.lines(directory + "/blocks.jsonl")],
                        "item", f"{name} blocks")
        require(set(rows_by_item) == set(blocks) == set(cards), f"{name}: incomplete or extra items")
        before = identity(evidence, directory + "/usb-before.jsonl")
        after = identity(evidence, directory + "/usb-after.jsonl")
        check(before == after, name, "board identity changed during run")
        check(before["sample_rate_hz"] == fmt["sample_rate_hz"], name, "unexpected board sample rate")
        if before["fw_dirty"]:
            warnings.append(f"{name}: firmware contains local changes; retain its source-manifest digest")
        counts = Counter()
        valid_blocks = 0
        for item, row in rows_by_item.items():
            context = f"{name}/item {item}"
            card, block, wanted = cards[item], blocks[item], expected[item]
            require(row["exact"] in ("True", "False") and row["block_ok"] in ("True", "False"),
                    f"{context}: invalid boolean")
            errors, received = int(row["bit_errors"]), int(row["bytes"])
            require(errors >= 0 and received >= 0, f"{context}: negative score")
            exact = row["exact"] == "True"
            check(not exact or (errors == 0 and received == fmt["payload_bytes"]), context,
                  "exact flag contradicts byte/error counts")
            check(row["file"] == card["file"] and int(row["seed"]) == card["seed"]
                  and row["label"] == wanted["label"], context, "scored corpus identity mismatch")
            check(row["block_ok"] == "True" and int(row["missed"]) == 0, context,
                  "score reports a transport failure")
            start_problems = len(problems)
            for field in (*BLOCK_ZERO, "uac_play_file_frames", "uac_play_sent_frames", "pcm_drained",
                          "uac_play_stream_bits", "uac_play_stream_channels"):
                integer(block[field], f"{context}: {field}")
            for field in BLOCK_MATCH:
                check(block[field] == wanted[field], context, f"block mismatch: {field}")
            for field in BLOCK_ZERO:
                check(block[field] == 0, context, f"nonzero board error: {field}")
            check(block["result"] == "done" and block["pcm_drained"] == 1, context, "incomplete playback")
            check(block["uac_play_stream_bits"] == fmt["usb_bits"]
                  and block["uac_play_stream_channels"] == fmt["usb_channels"], context, "unexpected USB format")
            valid_blocks += len(problems) == start_problems
            group = f"{card['arm']}:{card['cell']}"
            counts[group] += exact
            if not exact:
                failures[wanted["label"]].append({"run": name, "bit_errors": errors, "bytes": received})
        score = evidence.read(directory + "/SCORE.txt")
        score_match = re.search(r"exact payload per item:\s*(\d+)/(\d+)", score)
        require(score_match is not None, f"{name}: missing SCORE payload count")
        check(tuple(map(int, score_match.groups())) == (sum(counts.values()), len(cards)), name,
              "SCORE and item counts disagree")
        provenance = {"receiver_label": run.get("receiver_label", "unknown"),
                      "receivers": run.get("receivers", "unknown"), "board_before": before, "board_after": after}
        for key in ("receiver_binary", "receiver_config"):
            path = run.get(key)
            provenance[key] = {"path": path, "sha256": evidence.digest(path)} if path else None
            if not path:
                warnings.append(f"{name}: {key} unavailable; label is a declaration, not verified binary provenance")
        for group, threshold in gates.get("min_exact", {}).items():
            if counts[group] < threshold:
                gate_failures.append({"run": name, "group": group, "exact": counts[group], "minimum": threshold})
        reports.append({"run": name, "provenance": provenance,
                        "cells": {g: {"exact": counts[g], "n": len(seeds)} for g, seeds in sorted(groups.items())},
                        "arms": {arm: {"exact": sum(counts[g] for g in groups if g.startswith(arm + ":")),
                                       "n": sum(len(s) for g, s in groups.items() if g.startswith(arm + ":"))}
                                 for arm in ("A", "B")},
                        "valid_blocks": valid_blocks, "blocks": len(blocks)})

    preparation = spec["preparation"]
    jobs = unique(evidence.json(preparation["jobs"]), "output", "prepare jobs")
    results = unique(evidence.lines(preparation["results"]), "output", "prepare results")
    require(set(jobs) == set(results), "prepare job/result coverage differs")
    b_cards = {c["file"]: c for c in cards.values() if c["arm"] == "B"}
    require(len(b_cards) == sum(c["arm"] == "B" for c in cards.values()) and set(jobs) == set(b_cards),
            "prepare jobs must cover all B cards exactly once")
    matching = 0
    for output, job in jobs.items():
        require(Path(output).name == output and "/" not in output and "\\" not in output,
                "prepare output must be a filename")
        row, card = results[output], b_cards[output]
        digest = evidence.digest(preparation["host_wavs"].rstrip("/") + "/" + output)
        start_problems = len(problems)
        check(digest == job["host_wav_sha256"] == row["wav_sha256"] == row["snapshot"]["wav_sha256"]
              == card["sha256"], output, "board/host/card WAV hash mismatch")
        check(row["rc"] == 0 and row["complete"] is True and row["phase"] == 8
              and row["snapshot"]["phase"] == 8 and row["snapshot"]["error"] == "ok",
              output, "preparation not complete")
        check(row["output_frames"] == row["snapshot"]["output_frames"] == job["frames"] == card["frames"]
              and row["seed"] == row["snapshot"]["seed"] == job["seed"] == card["seed"]
              and row["snapshot"]["output"] == output and row["cell"] == job["cell"] == card["cell"],
              output, "preparation frame/seed/cell mismatch")
        journal = evidence.lines(preparation["journals"].rstrip("/") + "/" + output + ".jsonl")
        snapshots = [r["response"]["prepare"] for r in journal if "prepare" in r.get("response", {})]
        check(bool(snapshots) and snapshots[-1].get("phase") == 8
              and snapshots[-1].get("wav_sha256") == digest and snapshots[-1].get("error") == "ok"
              and snapshots[-1].get("output_frames") == job["frames"]
              and snapshots[-1].get("seed") == job["seed"] and snapshots[-1].get("output") == output,
              output, "raw final prepare snapshot mismatch")
        matching += len(problems) == start_problems
    repeat_count = 0
    require(("repeat_jobs" in preparation) == ("repeat_results" in preparation), "incomplete repeat configuration")
    if "repeat_jobs" in preparation:
        repeat_jobs = unique(evidence.json(preparation["repeat_jobs"]), "output", "repeat jobs")
        repeat_rows = unique(evidence.lines(preparation["repeat_results"]), "output", "repeat results")
        require(set(repeat_jobs) == set(repeat_rows), "repeat coverage mismatch")
        for output, job in repeat_jobs.items():
            row = repeat_rows[output]
            originals = [j for j in jobs.values() if (j["cell"], j["seed"]) == (job["cell"], job["seed"])]
            require(len(originals) == 1, f"{output}: ambiguous or missing original preparation")
            repeat_count += check(row["rc"] == 0 and row["complete"] is True and row["phase"] == 8
                                  and row["seed"] == row["snapshot"]["seed"] == job["seed"] and row["cell"] == job["cell"]
                                  and row["output_frames"] == row["snapshot"]["output_frames"] == job["frames"] == originals[0]["frames"]
                                  and row["snapshot"]["phase"] == 8 and row["snapshot"]["error"] == "ok"
                                  and row["snapshot"]["output"] == output
                                  and row["wav_sha256"] == row["snapshot"]["wav_sha256"] == job["host_wav_sha256"] == originals[0]["host_wav_sha256"],
                                  output, "repeat preparation mismatch")
    for artifact in spec.get("artifacts", []):
        evidence.digest(artifact)
    totals = {arm: {key: sum(r["arms"][arm][key] for r in reports) for key in ("exact", "n")} for arm in ("A", "B")}
    return {"schema": "prepared-comparison.summary/1", "campaign": spec["id"],
            "outcome": "failed" if problems or (gates["mode"] == "enforce" and gate_failures) else "passed",
            "evidence_outcome": "failed" if problems else "passed", "gates_mode": gates["mode"],
            "declared_scope": spec.get("description", ""), "declared_provenance": spec.get("provenance", {}),
            "cells": list(cells.values()), "format": fmt, "runs": reports, "totals": totals,
            "preparation": {"matched": matching, "total": len(jobs), "matching_repeats": repeat_count},
            "failures": dict(sorted(failures.items())),
            "persistent_failures": sorted(k for k, v in failures.items() if len(v) == len(runs)),
            "problems": problems, "gate_failures": gate_failures, "warnings": warnings}


def markdown(result: dict) -> str:
    def safe(value) -> str:
        return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").replace("`", "'")

    lines = [f"# Prepared-file comparison: {safe(result['campaign'])}", "",
             f"Audit outcome: **{result['outcome']}**. Payload gates: **{result.get('gates_mode', 'unavailable')}**.", "",
             "This command audits retained evidence. It does not run a board or receiver.", ""]
    if result["outcome"] == "invalid_evidence":
        return "\n".join(lines + [safe(result["error"]), ""])
    lines += [safe(result["declared_scope"]), "", "| Run | A exact | B exact | Valid board blocks |",
              "| --- | ---: | ---: | ---: |"]
    for run in result["runs"]:
        a, b = run["arms"]["A"], run["arms"]["B"]
        lines.append(f"| {safe(run['run'])} | {a['exact']}/{a['n']} | {b['exact']}/{b['n']} | {run['valid_blocks']}/{run['blocks']} |")
    a, b = result["totals"]["A"], result["totals"]["B"]
    lines += [f"| Total | {a['exact']}/{a['n']} | {b['exact']}/{b['n']} | |", "",
              "Repeated runs reuse the corpus; totals are not independent fading realizations. Equal seeds across A/B do not establish identical channels.", "",
              "| Run | Arm:cell | Exact |", "| --- | --- | ---: |"]
    for run in result["runs"]:
        for group, count in run["cells"].items():
            lines.append(f"| {safe(run['run'])} | {safe(group)} | {count['exact']}/{count['n']} |")
    prep = result["preparation"]
    lines += ["", f"Preparation matches: {prep['matched']}/{prep['total']}; matching repeats: {prep['matching_repeats']}.", "",
              "Saved board-reported hashes are compared with freshly hashed host WAVs; this is not a new card readback.", "",
              f"USB format: {result['format']['sample_rate_hz']} Hz, {result['format']['usb_bits']} bits, {result['format']['usb_channels']} channels.", "",
              "## Provenance", "", "Receiver labels are declarations; supplied binary/config artifacts are hashed separately.", ""]
    for run in result["runs"]:
        p = run["provenance"]
        lines += [f"- {safe(run['run'])}: receiver {safe(p['receiver_label'])}, receivers {safe(p['receivers'])}; "
                  f"board `{p['board_before']['fw_commit']}`, dirty={p['board_before']['fw_dirty']}, "
                  + (f"source manifest `{p['board_before'][SOURCE_DIGEST]}`." if SOURCE_DIGEST in p["board_before"]
                     else "identified by its commit (clean build).")]
        for key in ("receiver_binary", "receiver_config"):
            if p[key]:
                lines.append(f"  - {key}: `{safe(p[key]['path'])}`, SHA-256 `{p[key]['sha256']}`.")
    lines += ["", "## Cases failing in every run", ""]
    lines += [f"- {safe(label)}: bit errors " + ", ".join(str(r["bit_errors"]) for r in result["failures"][label])
              for label in result["persistent_failures"]] or ["None."]
    lines += ["", "## Declared campaign provenance", "", safe(json.dumps(result["declared_provenance"], sort_keys=True)), "",
              "See spec.json for cell definitions and evidence-sha256.json for the fingerprints of all consumed inputs."]
    for title, field in (("Evidence failures", "problems"), ("Payload gate failures", "gate_failures"), ("Provenance warnings", "warnings")):
        lines += ["", "## " + title, ""]
        lines += ["- " + safe(json.dumps(row) if isinstance(row, dict) else row) for row in result[field]] or ["None."]
    lines += ["", "A passed audit means evidence checks and any enforced payload thresholds passed. It does not mean every payload decoded.", "",
              "Prepared-file playback does not qualify live impairment DSP, concurrent preparation/playback, other USB formats, or full modem conformance.", ""]
    return "\n".join(lines)
