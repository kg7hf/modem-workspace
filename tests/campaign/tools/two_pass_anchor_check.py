#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Pass 2's anchor stays within its search through the input stage (modem-core-full#93 phase 1, #106).

The stage holds its delay back (the pre-filter's 1000 samples, plus the canceller's 36,000 with --cw-cancel, padded up to the
tool's 240-sample blocks: 1200 and 37,200) and then hands out each raw sample's conditioned twin at the same position, and app_decode keeps that stream as the capture pass 2 reads, so pass 1's
preamble stamp and the clock measurement's reference offset must agree in both configurations: within the anchored search's
+-4000 samples, and at the same place (the positions are the raw capture's). A clean 600S burst is rendered with the transmitter,
decoded with the best flags (--two-pass) with and without --cw-cancel, and the two_pass_clock line read back.

usage: two_pass_anchor_check.py <m110_tx_to_pcm> <m110_app_decode> [--keep DIR]
exit 0 when every check holds; 1 with the failing check named.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ANCHOR_SEARCH_SAMPLES = 4000   # transmit_clock.hpp bounded_coarse_half_samples
BLOCK_SAMPLES = 240            # the tool's capture block; the stage pads its delay to whole blocks
FILTER_DELAY_SAMPLES = 1000    # ReceiveBandLimit::group_delay_samples, always
CANCELLER_DELAY_SAMPLES = 36000  # CwToneCanceller::delay_samples, with --cw-cancel


def padded(members: int) -> int:
    return -(-members // BLOCK_SAMPLES) * BLOCK_SAMPLES
BEST_FLAGS = ["--engine", "siso", "--timing-track", "--turbo-cir-smoothing", "0.5", "--turbo-cir-adaptive", "8", "--turbo-cir-noise-aware", "--two-pass"]


def decode(app: Path, wav: Path, flags: list[str]) -> dict:
    out = subprocess.run([str(app), str(wav)] + flags, capture_output=True, text=True, check=False).stdout
    clock = re.search(r"^two_pass_clock .*?reference_offset=(-?\d+).*?preamble_sample=(\d+)", out, re.M)
    pass2 = re.search(r"^two_pass pass=2 .*?exact=(\d)", out, re.M)
    delay = re.search(r"stage_delay=(\d+)", out)
    return {"reference_offset": int(clock.group(1)) if clock else None, "preamble_sample": int(clock.group(2)) if clock else None,
            "pass2_ran": pass2 is not None, "stage_delay": int(delay.group(1)) if delay else 0, "output": out}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tx")
    ap.add_argument("app")
    ap.add_argument("--keep", default="")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(a.keep) if a.keep else Path(tmp)
        work.mkdir(parents=True, exist_ok=True)
        wav = work / "burst600S.wav"
        tx, app = Path(a.tx).resolve(), Path(a.app).resolve()
        subprocess.run([str(tx), "--bits", "16", "600", "short", str(wav), "TWO PASS ANCHOR CHECK " * 8], check=True, capture_output=True)
        plain = decode(app, wav, BEST_FLAGS)
        staged = decode(app, wav, BEST_FLAGS + ["--cw-cancel"])
    failures = []
    for name, run in (("plain", plain), ("staged", staged)):
        if run["reference_offset"] is None:
            failures.append(f"{name}: no two_pass_clock line (pass 2 did not measure a clock)")
            continue
        if not run["pass2_ran"]:
            failures.append(f"{name}: pass 2 did not run")
        apart = abs(run["reference_offset"] - run["preamble_sample"])
        if apart > ANCHOR_SEARCH_SAMPLES:
            failures.append(f"{name}: reference_offset {run['reference_offset']} is {apart} samples from the anchor {run['preamble_sample']} (search +-{ANCHOR_SEARCH_SAMPLES})")
        print(f"{name}: preamble_sample={run['preamble_sample']} reference_offset={run['reference_offset']} apart={apart} stage_delay={run['stage_delay']}")
    if plain["reference_offset"] is not None and staged["reference_offset"] is not None:
        if plain["stage_delay"] != padded(FILTER_DELAY_SAMPLES):
            failures.append(f"plain: stage_delay {plain['stage_delay']}, expected {padded(FILTER_DELAY_SAMPLES)}")
        if staged["stage_delay"] != padded(FILTER_DELAY_SAMPLES + CANCELLER_DELAY_SAMPLES):
            failures.append(f"staged: stage_delay {staged['stage_delay']}, expected {padded(FILTER_DELAY_SAMPLES + CANCELLER_DELAY_SAMPLES)}")
        moved = staged["reference_offset"] - plain["reference_offset"]
        if moved != 0:
            failures.append(f"the reference offset moved by {moved} samples with the stage, expected 0 (positions are the raw capture's)")
    for failure in failures:
        print("FAIL:", failure)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
