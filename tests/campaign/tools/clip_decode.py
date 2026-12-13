#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Offline decode of a live-capture clip (P33 step 3b): best flags and two-pass, reporting the
octets, the EOM and the agreement of the two passes.

The clip is a capture-monitor WAV (48 kHz, mono, 16-bit, a pre-roll before the burst). The
decoder is m110_app_decode with the best flags and --two-pass; each pass's octets are read from
its two_pass_payload lines (their SHA-256 by default; the octets themselves only with --hex, which
passes --payload-hex to the decoder), the chosen pass from two_pass_choice. The report is one
JSON object (schema m110-clip-decode/2) and, when --out is given, the chosen octets as
<stem>.offline.bin beside a <stem>.offline.json. The octets are ciphertext: they are written,
never interpreted, and never into a git work tree (--out inside one is refused). When the
clip's sidecar (<stem>.json) and its live octets (<stem>.bin) are beside it, the report also
says whether the offline octets equal the live monitor's.

usage: clip_decode.py <m110_app_decode> <clip.wav> [--out DIR] [--no-two-pass] [--hex]
exit 0 when the decoder ran (a clip with no acquisition is still a report); 2 on a tool failure or a refused --out.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

BEST_FLAGS = ["--engine", "siso", "--timing-track", "--turbo-cir-smoothing", "0.5", "--turbo-cir-adaptive", "8", "--turbo-cir-noise-aware"]
SCHEMA = "m110-clip-decode/2"


def inside_git_work_tree(directory: Path) -> bool:
    """Whether the directory (or the nearest existing parent) is inside a git work tree: the
    octets must never land where a commit could pick them up."""
    probe = directory
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        result = subprocess.run(["git", "-C", str(probe), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, check=False)
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def run_decoder(app: Path, wav: Path, two_pass: bool, hex_octets: bool = False) -> str:
    command = [str(app), str(wav)] + BEST_FLAGS + (["--two-pass"] if two_pass else []) + (["--payload-hex"] if hex_octets else [])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"m110_app_decode exited {result.returncode}: {result.stderr.strip()[:200]}")
    return result.stdout


def parse(out: str, hex_octets: bool = False) -> dict:
    report: dict = {"acquired": False, "passes": {}, "choice": None, "burst": None}
    burst = re.search(r"^burst=0 start=([\d.]+) .*?correlation=([\d.]+) frequency_offset_hz=(-?[\d.]+) .*?first_body_symbol=(\d+) supporting_segments=(\d+) mode=(\S+)", out, re.M)
    if burst:
        report["acquired"] = True
        report["burst"] = {"start_seconds": float(burst.group(1)), "correlation": float(burst.group(2)), "frequency_offset_hz": float(burst.group(3)),
                           "first_body_symbol": int(burst.group(4)), "supporting_segments": int(burst.group(5)), "mode": burst.group(6)}
    for m in re.finditer(r"^two_pass pass=(\d) mode=(\S+) blocks=(\d+) bytes=(\d+) eom_exact=(\d) eom_bit_errors=(\d+) agreement=([\d.]+)", out, re.M):
        report["passes"][m.group(1)] = {"mode": m.group(2), "blocks": int(m.group(3)), "octets": int(m.group(4)), "eom_exact": m.group(5) == "1",
                                        "eom_bit_errors": int(m.group(6)), "turbo_agreement": float(m.group(7))}
    for m in re.finditer(r"^two_pass_payload pass=(\d) octets=(\d+) eom=(\S+) eom_bit_errors=(\d+) (hex|sha256)=([0-9a-f]*)", out, re.M):
        entry = report["passes"].setdefault(m.group(1), {})
        entry.update({"eom": m.group(3), "eom_bit_errors": int(m.group(4)), "octets": int(m.group(2))})
        if m.group(5) == "hex":
            data = bytes.fromhex(m.group(6))
            entry.update({"hex": m.group(6), "sha256": hashlib.sha256(data).hexdigest()})
        else:
            entry["sha256"] = m.group(6)
    choice = re.search(r"^two_pass_choice=(\S+)", out, re.M)
    report["choice"] = choice.group(1) if choice else None
    clock = re.search(r"^two_pass_clock est_ppm=(-?[\d.]+) quality=([\d.]+) windows=(\d+) converged=(\d)", out, re.M)
    if clock:
        report["clock"] = {"est_ppm": float(clock.group(1)), "quality": float(clock.group(2)), "windows": int(clock.group(3)), "converged": clock.group(4) == "1"}
    final = re.search(r"^  payload_hex=([0-9a-f]*)\n  payload_ascii=.*\n  eom=(\S+) eom_bit_errors=(\d+)", out, re.M)
    if final:
        data = bytes.fromhex(final.group(1))
        report["delivered"] = {"octets": len(data), "sha256": hashlib.sha256(data).hexdigest(), "eom": final.group(2), "eom_bit_errors": int(final.group(3))}
        if hex_octets:
            report["delivered"]["hex"] = final.group(1)
        else:
            report["_delivered_bytes"] = data  # for the .bin and the live comparison; dropped from the JSON
    return agreement_of(report)


def agreement_of(report: dict) -> dict:
    """The two passes' agreement: octet by octet when both passes' octets are in the clear,
    else by their digests and sizes (identical or not; the differing count unknown)."""
    one, two = report["passes"].get("1"), report["passes"].get("2")
    if one is None or two is None:
        report["pass_agreement"] = None
        return report
    if "hex" in one and "hex" in two:
        a, b = bytes.fromhex(one["hex"]), bytes.fromhex(two["hex"])
        differing = sum(x != y for x, y in zip(a, b)) + abs(len(a) - len(b))
        report["pass_agreement"] = {"identical": differing == 0, "differing_octets": differing, "pass1_octets": len(a), "pass2_octets": len(b)}
    else:
        report["pass_agreement"] = {"identical": one.get("sha256") == two.get("sha256") and one.get("octets") == two.get("octets"), "differing_octets": None,
                                    "pass1_octets": one.get("octets"), "pass2_octets": two.get("octets")}
    return report


def live_comparison(wav: Path, report: dict) -> dict | None:
    sidecar = wav.with_suffix(".json")
    live_bin = wav.with_suffix(".bin")
    if not sidecar.exists():
        return None
    side = json.loads(sidecar.read_text(encoding="utf-8"))
    comparison = {"sidecar": sidecar.name, "live_mode": side.get("burst", {}).get("mode"), "live_end_reason": side.get("burst", {}).get("end_reason"),
                  "live_eom_found": side.get("burst", {}).get("eom_found"), "live_octets_file": live_bin.name if live_bin.exists() else None}
    delivered = report.get("delivered")
    if live_bin.exists() and delivered:
        live = live_bin.read_bytes()
        offline = report.get("_delivered_bytes") if "_delivered_bytes" in report else bytes.fromhex(delivered["hex"])
        comparison["live_octets"] = len(live)
        comparison["identical_to_live"] = live == offline
        comparison["differing_octets"] = sum(x != y for x, y in zip(live, offline)) + abs(len(live) - len(offline))
    return comparison


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("app")
    ap.add_argument("clip")
    ap.add_argument("--out", default="")
    ap.add_argument("--no-two-pass", action="store_true")
    ap.add_argument("--hex", action="store_true", help="the octets in the clear in the report (their SHA-256 alone otherwise)")
    a = ap.parse_args()
    app, wav = Path(a.app).resolve(), Path(a.clip).resolve()
    if a.out and inside_git_work_tree(Path(a.out).resolve()):
        print(f"FAIL: --out {a.out} is inside a git work tree; the octets must not land where a commit could pick them up", file=sys.stderr)
        return 2
    try:
        out = run_decoder(app, wav, not a.no_two_pass, a.hex)
    except (RuntimeError, OSError) as error:
        print("FAIL:", error, file=sys.stderr)
        return 2
    report = parse(out, a.hex)
    delivered_bytes = report.pop("_delivered_bytes", None)
    report.update({"schema": SCHEMA, "clip": wav.name, "clip_sha256": hashlib.sha256(wav.read_bytes()).hexdigest(), "decoder": app.name,
                   "flags": BEST_FLAGS + ([] if a.no_two_pass else ["--two-pass"]) + (["--payload-hex"] if a.hex else []), "octets_in_the_clear": a.hex})
    if delivered_bytes is not None:
        report["_delivered_bytes"] = delivered_bytes
    live = live_comparison(wav, report)
    report.pop("_delivered_bytes", None)
    if live is not None:
        report["live"] = live
    text = json.dumps(report, indent=2)
    if a.out:
        out_dir = Path(a.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / (wav.stem + ".offline.json")).write_text(text + "\n", encoding="utf-8")
        if delivered_bytes is not None:
            (out_dir / (wav.stem + ".offline.bin")).write_bytes(delivered_bytes)
        elif report.get("delivered", {}).get("hex"):
            (out_dir / (wav.stem + ".offline.bin")).write_bytes(bytes.fromhex(report["delivered"]["hex"]))
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
