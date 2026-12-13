# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Minimal PCM WAV reading and writing, stdlib only (wave, struct, array).

Samples are signed integers at the file's own bit depth (16 or 24 bit). Odd-length data chunks get the RIFF pad byte, which the board's card checks and the signal-lab renderer require.
"""
from __future__ import annotations

import array
import struct
import sys
import wave
from pathlib import Path


class WavError(ValueError):
    pass


def read_wav(path: str | Path) -> tuple[int, int, int, list[int]]:
    """Returns (rate, channels, width_bytes, samples) with interleaved samples as signed ints."""
    with wave.open(str(path), "rb") as handle:
        rate, channels, width, frames = handle.getframerate(), handle.getnchannels(), handle.getsampwidth(), handle.getnframes()
        raw = handle.readframes(frames)
    count = frames * channels
    if width == 2:
        samples = array.array("h")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
        return rate, channels, width, samples.tolist()
    if width == 3:
        out = []
        for index in range(count):
            value = raw[3 * index] | (raw[3 * index + 1] << 8) | (raw[3 * index + 2] << 16)
            out.append(value - (1 << 24) if value >= 1 << 23 else value)
        return rate, channels, width, out
    raise WavError(f"{path}: {8 * width}-bit PCM is not supported")


def write_wav(path: str | Path, rate: int, samples: list[int], width: int = 2, channels: int = 1) -> None:
    if width == 2:
        data = array.array("h", samples)
        if sys.byteorder == "big":
            data.byteswap()
        raw = data.tobytes()
    elif width == 3:
        raw = b"".join((value & 0xFFFFFF).to_bytes(3, "little") for value in samples)
    else:
        raise WavError(f"{8 * width}-bit PCM is not supported")
    pad = b"\x00" if len(raw) % 2 else b""
    header = (b"RIFF" + struct.pack("<I", 36 + len(raw) + len(pad)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * width, channels * width, 8 * width)
              + b"data" + struct.pack("<I", len(raw)))
    Path(path).write_bytes(header + raw + pad)


def with_lead_silence(samples: list[int], rate: int, seconds: float) -> list[int]:
    return [0] * int(round(seconds * rate)) + list(samples)
