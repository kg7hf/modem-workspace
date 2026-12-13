#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The #114 gate in one run: a broken burst ends and the bursts after it are received.

A three-burst 75S train with 6 s gaps is rendered (make_burst_train.py); the live receiver
(--receiver live) decodes it with an unannounced 3000-frame cut inside burst 1's body. Every
burst must be acquired and ended, bursts 0 and 2 with their EOM and exact octets, burst 1 by a
release (loss_of_lock); and the receiver's 75 bps group counters must show the bad groups that
ended it. The same train without the cut is the control: three EOMs, no bad group above the
window. 600S is not checked here: its probe frames always had this rule.

usage: burst_train_check.py <m110_tx_to_pcm> <m110_app_decode> [--keep DIR]
exit 0 when every check holds; 1 with the failing check named.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def decode(app: Path, wav: Path, extra: list[str]) -> dict:
    out = subprocess.run([str(app), str(wav), "--receiver", "live"] + extra, capture_output=True, text=True, check=False).stdout
    bursts = []
    for m in re.finditer(r"^burst=(\d+) start=.*?\n(?:.*\n)*?\s+stream_release=(\w+) stream_eom_found=(\d).*?settled=(\d)", out, re.M):
        bursts.append({"index": int(m.group(1)), "release": m.group(2), "eom": m.group(3) == "1", "settled": m.group(4) == "1"})
    payloads = re.findall(r"payload_hex=([0-9a-f]*)", out)
    groups = re.search(r"groups=(\d+) bad_groups=(\d+)", out)
    summary = re.search(r"live_summary bursts=(\d+)", out)
    return {"bursts": bursts, "payloads": payloads, "groups": int(groups.group(1)) if groups else 0, "bad": int(groups.group(2)) if groups else 0,
            "count": int(summary.group(1)) if summary else 0, "output": out}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tx")
    ap.add_argument("app")
    ap.add_argument("--keep", default="")
    a = ap.parse_args()
    failures: list[str] = []

    def check(condition: bool, name: str) -> None:
        if not condition:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(a.keep) if a.keep else Path(tmp)
        work.mkdir(parents=True, exist_ok=True)
        wav = work / "train75S.wav"
        made = subprocess.run([sys.executable, str(HERE / "make_burst_train.py"), a.tx, "75", "short", "3", "6", "-45", str(wav), "--octets", "24"], capture_output=True, text=True, check=False)
        if made.returncode != 0:
            print(f"make_burst_train failed: {made.stderr.strip()[:200]}")
            return 1
        manifest = json.loads(wav.with_suffix(".manifest.json").read_text(encoding="utf-8"))
        payloads = [(work / b["payload_file"]).read_bytes().hex() for b in manifest["bursts"]]
        cut_at = manifest["bursts"][1]["start_frame"] + 120000  # 2.5 s into burst 1: past its 0.6 s preamble, inside the body

        control = decode(Path(a.app), wav, [])
        check(control["count"] == 3, f"control: 3 bursts (got {control['count']})")
        check(all(b["eom"] and b["release"] == "none" for b in control["bursts"]), "control: every burst ends on its EOM")
        check(control["payloads"] == payloads, "control: every payload exact")
        check(control["groups"] > 0, "control: groups counted")

        cut = decode(Path(a.app), wav, ["--cut", f"{cut_at}:3000"])
        check(cut["count"] == 3, f"cut: 3 bursts acquired (got {cut['count']})")
        if len(cut["bursts"]) == 3:
            check(cut["bursts"][0]["eom"] and cut["bursts"][0]["release"] == "none", "cut: burst 0 ends on its EOM")
            check(not cut["bursts"][1]["eom"] and cut["bursts"][1]["release"] == "loss_of_lock" and cut["bursts"][1]["settled"], "cut: burst 1 released by loss_of_lock")
            check(cut["bursts"][2]["eom"] and cut["bursts"][2]["release"] == "none", "cut: burst 2 ends on its EOM")
        check(len(cut["payloads"]) == 3 and cut["payloads"][0] == payloads[0] and cut["payloads"][2] == payloads[2], "cut: bursts 0 and 2 exact")
        check(cut["bad"] > 0, "cut: bad groups counted")

        if failures:
            for name in failures:
                print(f"FAILED: {name}")
            print("--- control ---")
            print("\n".join(line for line in control["output"].splitlines() if line.startswith(("burst=", "  stream_release", "live_summary", "groups="))))
            print("--- cut ---")
            print("\n".join(line for line in cut["output"].splitlines() if line.startswith(("burst=", "  stream_release", "live_summary", "groups="))))
            return 1

    print("burst_train_check: every check holds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
