#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The whole-burst route decodes the same burst the same way at any input level (kg7hf/modem-core-full#206).

A 600S burst with a known payload is rendered with the transmitter, given seeded noise at 6 dB SNR, and written
twice as 24-bit PCM: 12 dB below the transmitter's full scale (so nothing clips) and 30 dB below that. The receiver normalises each burst at its
preamble, so everything after that gain sees one level; the decoder's turbo diagnostics (each iteration's changed
bits, a-priori variance, symbol gain and agreement, and each block's reference symbol errors) and the delivered
payload must therefore be the same at both levels. app_decode's turbo host once kept the symbols tapped before the
gain was announced (the training span and the preamble tail the engine cancels as known symbols) at the raw level
beside a scaled body, so these lines moved with the level.

usage: level_invariance_check.py <m110_tx_to_pcm> <m110_app_decode> [--keep DIR]
exit 0 when every check holds; 1 with the failing check named.
"""
from __future__ import annotations

import argparse
import math
import random
import re
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

ROUTES = {"gov": ["--engine", "siso"],
          "best": ["--engine", "siso", "--timing-track", "--turbo-cir-smoothing", "0.5", "--turbo-cir-adaptive", "8", "--turbo-cir-noise-aware"]}
QUIET_DB = -30.0
NOMINAL_DB = -12.0   # the reference level below the transmitter's full scale, so the noisy burst never clips
SNR_DB = 6.0
SEED = 20612


def read_pcm16(path: Path) -> tuple[list[int], int]:
    with wave.open(str(path), "rb") as src:
        if src.getsampwidth() != 2 or src.getnchannels() != 1:
            raise RuntimeError(f"{path.name}: expected 16-bit mono")
        raw = src.readframes(src.getnframes())
        return list(struct.unpack(f"<{len(raw) // 2}h", raw)), src.getframerate()


def write_pcm24(path: Path, samples: list[float], rate: int) -> None:
    raw = bytearray()
    for value in samples:
        code = max(-(1 << 23), min((1 << 23) - 1, round(value * (1 << 23))))
        raw += (code & 0xFFFFFF).to_bytes(3, "little")
    with wave.open(str(path), "wb") as dst:
        dst.setnchannels(1)
        dst.setsampwidth(3)
        dst.setframerate(rate)
        dst.writeframes(bytes(raw))


def diagnostics(out: str) -> list[str]:
    """The lines that must not move with the level: the turbo iterations and blocks, and the delivered copy."""
    keep = re.compile(r"^\s*(turbo_iteration=|block=\d+ reference_symbol_errors=|payload_hex=|eom=|exact_payload=)")
    return [line.strip() for line in out.splitlines() if keep.match(line)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tx")
    ap.add_argument("app")
    ap.add_argument("--keep", default="")
    ap.add_argument("--quiet-db", type=float, default=QUIET_DB, help=f"the second level, dB below the transmitter's (default {QUIET_DB:g})")
    a = ap.parse_args()
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(a.keep) if a.keep else Path(temporary)
        work.mkdir(parents=True, exist_ok=True)
        payload = bytes(random.Random(SEED).randrange(256) for _ in range(96))
        (work / "payload.bin").write_bytes(payload)
        clean = work / "clean.wav"
        subprocess.run([a.tx, "--bits", "16", "600", "short", str(clean), "--file", str(work / "payload.bin")], check=True, capture_output=True)
        samples, rate = read_pcm16(clean)
        signal = [value / 32768.0 for value in samples]
        active = [value for value in signal if value]
        rms = math.sqrt(sum(value * value for value in active) / len(active))
        noise = rms * 10.0 ** (-SNR_DB / 20.0)
        generator = random.Random(SEED)
        nominal = 10.0 ** (NOMINAL_DB / 20.0)
        noisy = [nominal * (value + generator.gauss(0.0, noise)) for value in signal]
        quiet = 10.0 ** (a.quiet_db / 20.0)
        nominal_wav, quiet_wav = work / "nominal.wav", work / "quiet.wav"
        write_pcm24(nominal_wav, noisy, rate)
        write_pcm24(quiet_wav, [quiet * value for value in noisy], rate)
        for name, flags in ROUTES.items():
            outputs = {}
            for level, wav in (("nominal", nominal_wav), ("quiet", quiet_wav)):
                result = subprocess.run([a.app, str(wav), "--expect-file", str(work / "payload.bin"), *flags], capture_output=True, text=True, check=False)
                outputs[level] = diagnostics(result.stdout)
            if not outputs["nominal"] or not any(line.startswith("turbo_iteration=") for line in outputs["nominal"]):
                failures.append(f"{name}: the decoder printed no turbo diagnostics")
            elif outputs["nominal"] != outputs["quiet"]:
                moved = next(index for index, (x, y) in enumerate(zip(outputs["nominal"] + [""], outputs["quiet"] + [""])) if x != y)
                failures.append(f"{name}: {a.quiet_db:g} dB decodes differently; first change: {outputs['nominal'][moved] if moved < len(outputs['nominal']) else '(none)'}"
                                f" against {outputs['quiet'][moved] if moved < len(outputs['quiet']) else '(none)'}")
            else:
                print(f"{name}: {len(outputs['nominal'])} diagnostic lines identical at 0 and {a.quiet_db:g} dB")
    for failure in failures:
        print(f"FAIL {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
