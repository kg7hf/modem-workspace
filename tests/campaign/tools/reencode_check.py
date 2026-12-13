#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The re-encode check end to end (P33 step 3a): a clip plus the decoded octets, re-modulated and
correlated with the received body after the receiver's own sync.

A 600S burst with a known payload is rendered with the transmitter and decoded with the best flags
and --reencode <payload>; every block must agree (c_data above the threshold, the probe channel
explaining the data symbols) and the receiver must have equalized every block. The same clip with a
wrong payload must read suspect on the data symbols while the probes still agree, which is why the
screen reads the data symbols alone. The JSON report must parse and carry the same screens.

usage: reencode_check.py <m110_tx_to_pcm> <m110_app_decode> [--keep DIR]
exit 0 when every check holds; 1 with the failing check named.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

BEST_FLAGS = ["--engine", "siso", "--timing-track", "--turbo-cir-smoothing", "0.5", "--turbo-cir-adaptive", "8", "--turbo-cir-noise-aware"]


def decode(app: Path, wav: Path, octets: Path, report: Path, extra: list[str] | None = None, burst: int = 0) -> tuple[dict, list[dict], str]:
    out = subprocess.run([str(app), str(wav)] + BEST_FLAGS + ["--reencode", str(octets), "--reencode-out", str(report)] + (extra or []), capture_output=True, text=True, check=False).stdout
    summary = re.search(rf"^reencode pass=1 burst={burst} (.*)$", out, re.M)
    fields = dict(item.split("=", 1) for item in summary.group(1).split()) if summary else {}
    blocks = [dict(item.split("=", 1) for item in line.split()[1:]) for line in re.findall(rf"^reencode_block pass=1 burst={burst} .*$", out, re.M)]
    return fields, blocks, out


def read_wav(path: Path) -> tuple[bytes, int]:
    """The 16-bit mono frames and the rate (the burst is rendered with --bits 16 for this)."""
    with wave.open(str(path), "rb") as src:
        if src.getsampwidth() != 2 or src.getnchannels() != 1:
            raise RuntimeError(f"{path.name}: expected 16-bit mono, found {src.getsampwidth() * 8}-bit {src.getnchannels()}-channel")
        return src.readframes(src.getnframes()), src.getframerate()


def write_wav(path: Path, data: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as dst:
        dst.setnchannels(1)
        dst.setsampwidth(2)
        dst.setframerate(rate)
        dst.writeframes(data)


def shifted_copy(src: Path, dst: Path, hertz: float) -> bool:
    """The burst's carrier moved by `hertz` (the analytic signal rotated, so a true shift, not a
    pair of sidebands); False when numpy is not there to do it."""
    try:
        import numpy as np  # noqa: PLC0415
    except ImportError:
        return False
    data, rate = read_wav(src)
    x = np.frombuffer(data, dtype=np.int16).astype(np.float64)
    spectrum = np.fft.fft(x)
    half = len(x) // 2
    spectrum[half + 1:] = 0.0  # the analytic signal: the negative frequencies dropped
    spectrum[1:half] *= 2.0
    analytic = np.fft.ifft(spectrum)
    t = np.arange(len(x)) / rate
    shifted = np.real(analytic * np.exp(2j * np.pi * hertz * t))
    write_wav(dst, np.clip(shifted, -32768, 32767).astype(np.int16).tobytes(), rate)
    return True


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
        generator = random.Random(33)
        payload = bytes(generator.randrange(256) for _ in range(120))
        right = work / "payload.bin"
        right.write_bytes(payload)
        wrong = work / "wrong.bin"
        wrong.write_bytes(bytes(generator.randrange(256) for _ in range(120)))
        wav = work / "burst.wav"
        rendered = subprocess.run([a.tx, "--bits", "16", "600", "short", str(wav), "--file", str(right)], capture_output=True, text=True, check=False)
        if rendered.returncode != 0:
            print(f"m110_tx_to_pcm failed: {rendered.stderr.strip()[:200]}")
            return 1

        # 960 payload + 32 EOM + 144 flush bits over 360-bit blocks: 4 blocks.
        fields, blocks, out = decode(Path(a.app), wav, right, work / "right.json")
        check(bool(fields), "right: reencode summary line present")
        if fields:
            check(fields["screen"] == "consistent", f"right: screen consistent (got {fields['screen']} {fields.get('reason')})")
            check(fields["blocks_expected"] == "4", f"right: 4 blocks expected (got {fields['blocks_expected']})")
            check(fields["blocks_received"] == fields["blocks_expected"], "right: every block received")
            check(fields["blocks_equalized"] == fields["blocks_expected"], "right: every block equalized")
            check(float(fields["c_frames_min"]) > 0.9, f"right: c_frames_min > 0.9 (got {fields['c_frames_min']})")
            check(float(fields["c_data_min"]) > 0.9, f"right: c_data_min > 0.9 (got {fields['c_data_min']})")
            check(float(fields["fit_data_min"]) > 0.9, f"right: fit_data_min > 0.9 (got {fields['fit_data_min']})")
            check(fields["eom"] == "1", "right: the receiver found the EOM")
        check(len(blocks) == 4, f"right: 4 reencode_block lines (got {len(blocks)})")
        for block in blocks:
            check(float(block["c_probe"]) > 0.9, f"right: block {block['block']} c_probe > 0.9 (got {block['c_probe']})")
            check(float(block["c_probe_frames"]) > 0.9, f"right: block {block['block']} c_probe_frames > 0.9 (got {block['c_probe_frames']})")
            check(abs(float(block["frequency_hz"])) < 1.0, f"right: block {block['block']} residual carrier under 1 Hz (got {block['frequency_hz']})")
        report = json.loads((work / "right.json").read_text(encoding="utf-8"))
        check(report["schema"] == "m110-reencode-check/3", "right: report schema")
        check(len(report["results"]) == 1 and report["results"][0]["screen"] == "consistent", "right: report screen consistent")
        check(len(report["results"][0]["blocks"]) == 4 and len(report["results"][0]["blocks"][0]["frames_c_data"]) == 36, "right: report blocks and frames")

        fields_wrong, blocks_wrong, out_wrong = decode(Path(a.app), wav, wrong, work / "wrong.json")
        check(bool(fields_wrong), "wrong: reencode summary line present")
        if fields_wrong:
            check(fields_wrong["screen"] == "suspect" and fields_wrong["reason"] == "below_threshold", f"wrong: screen suspect below_threshold (got {fields_wrong['screen']} {fields_wrong.get('reason')})")
            check(float(fields_wrong["c_frames_min"]) < 0.35, f"wrong: c_frames_min < 0.35, the 1/sqrt(20) floor is 0.22 (got {fields_wrong['c_frames_min']})")
            check(float(fields_wrong["c_data_min"]) < 0.3, f"wrong: c_data_min < 0.3 (got {fields_wrong['c_data_min']})")
            check(float(fields_wrong["fit_data_min"]) < 0.3, f"wrong: fit_data_min < 0.3 (got {fields_wrong['fit_data_min']})")
        for block in blocks_wrong:
            check(float(block["c_probe"]) > 0.9, f"wrong: block {block['block']} c_probe > 0.9 (got {block['c_probe']})")
        report_wrong = json.loads((work / "wrong.json").read_text(encoding="utf-8"))
        check(report_wrong["results"][0]["screen"] == "suspect", "wrong: report screen suspect")

        # The carrier moved by +2 and -2 Hz: the acquisition's frequency comes off first, the
        # per-block residual reads under 1 Hz either way, and the screen still reads consistent.
        for hertz in (2.0, -2.0):
            moved = work / f"burst{hertz:+.0f}hz.wav"
            if not shifted_copy(wav, moved, hertz):
                print("note: numpy is not available; the carrier-offset cases were skipped")
                break
            fields_moved, blocks_moved, _ = decode(Path(a.app), moved, right, work / f"moved{hertz:+.0f}.json")
            check(bool(fields_moved) and fields_moved["screen"] == "consistent", f"carrier {hertz:+.0f} Hz: screen consistent (got {fields_moved.get('screen')} {fields_moved.get('reason')})")
            for block in blocks_moved:
                check(abs(float(block["frequency_hz"])) < 1.0, f"carrier {hertz:+.0f} Hz: block {block['block']} residual under 1 Hz (got {block['frequency_hz']})")

        # Octets that need more blocks than the burst carries (the right payload and 120 more:
        # six blocks against the four the receiver equalized) read suspect for that reason, not
        # for the figure: short when the tap stopped before the sixth block, unequalized when
        # the tap ran on through the tail (the front end keeps producing symbols after the
        # release) but the receiver never equalized those blocks.
        longer = work / "longer.bin"
        longer.write_bytes(payload + bytes(generator.randrange(256) for _ in range(120)))
        fields_long, _, _ = decode(Path(a.app), wav, longer, work / "longer.json")
        check(bool(fields_long), "short: reencode summary line present")
        if fields_long:
            check(int(fields_long["blocks_equalized"]) < int(fields_long["blocks_expected"]), f"short: fewer blocks equalized than expected ({fields_long['blocks_equalized']} of {fields_long['blocks_expected']})")
            check(fields_long["screen"] == "suspect" and fields_long["reason"] in ("short", "unequalized"), f"short: screen suspect short|unequalized (got {fields_long['screen']} {fields_long.get('reason')})")

        # The burst's last block and its EOM replaced by noise at the signal's level: whatever
        # the receiver makes of the end (its tolerant EOM read may still fire), the screen must
        # not read consistent.
        data, rate = read_wav(wav)
        body_start = (1435 + 3 * 1440) * 20 * 2
        import struct
        noise = struct.pack(f"<{(len(data) - body_start) // 2}h", *(generator.randrange(-6000, 6000) for _ in range((len(data) - body_start) // 2)))
        no_eom = work / "no_eom.wav"
        write_wav(no_eom, data[:body_start] + noise, rate)
        fields_cut, _, _ = decode(Path(a.app), no_eom, right, work / "no_eom.json")
        check(bool(fields_cut), "no EOM: reencode summary line present")
        if fields_cut:
            check(fields_cut["screen"] != "consistent", f"noise tail: not consistent (got {fields_cut['screen']} {fields_cut.get('reason')})")

        # Two bursts in one capture: the octets are bound to one of them (--reencode-burst), the
        # other is not screened for that reason.
        silence = bytes(2 * rate)
        pair = work / "pair.wav"
        write_wav(pair, data + silence + data, rate)
        fields_first, _, out_pair = decode(Path(a.app), pair, right, work / "pair0.json")
        check(fields_first.get("screen") == "consistent", f"pair: burst 0 screened consistent by default (got {fields_first.get('screen')} {fields_first.get('reason')})")
        second_unscreened = re.search(r"^reencode pass=1 burst=1 .*screen=not_screened reason=other_burst", out_pair, re.M)
        check(second_unscreened is not None, "pair: burst 1 not screened (other_burst) by default")
        fields_second, _, out_pair_1 = decode(Path(a.app), pair, right, work / "pair1.json", ["--reencode-burst", "1"], burst=1)
        check(fields_second.get("screen") == "consistent", f"pair: burst 1 screened consistent with --reencode-burst 1 (got {fields_second.get('screen')} {fields_second.get('reason')})")
        first_unscreened = re.search(r"^reencode pass=1 burst=0 .*screen=not_screened reason=other_burst", out_pair_1, re.M)
        check(first_unscreened is not None, "pair: burst 0 not screened with --reencode-burst 1")

        # A capture gap: a clip whose sidecar recorded one is not screened (--reencode-gap, the
        # reason named); a tenth of a second spliced out of the body unannounced, which the
        # alignment track cannot cross, must not read consistent either.
        fields_gap, _, _ = decode(Path(a.app), wav, right, work / "gap.json", ["--reencode-gap"])
        check(fields_gap.get("screen") == "not_screened" and fields_gap.get("reason") == "capture_gap", f"gap: not screened for the capture gap (got {fields_gap.get('screen')} {fields_gap.get('reason')})")
        hole_at = (len(data) // 2) // 2 * 2
        spliced = work / "spliced.wav"
        write_wav(spliced, data[:hole_at] + data[hole_at + 4800 * 2:], rate)
        fields_spliced, _, _ = decode(Path(a.app), spliced, right, work / "spliced.json")
        check(fields_spliced.get("screen") != "consistent", f"spliced gap: not consistent (got {fields_spliced.get('screen')} {fields_spliced.get('reason')})")

        if failures:
            for name in failures:
                print(f"FAILED: {name}")
            print("--- right decode ---")
            print("\n".join(line for line in out.splitlines() if line.startswith(("burst=", "reencode", "  payload_hex", "  eom="))))
            print("--- wrong decode ---")
            print("\n".join(line for line in out_wrong.splitlines() if line.startswith("reencode")))
            return 1

    print("reencode_check: every check holds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
