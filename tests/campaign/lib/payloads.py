# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Known payloads, pure Python.

pn11 is the MIL-STD-188-110 / JITC "2047 test pattern" (ITU-T O.153 2^11-1 sequence, x^11 + x^9 + 1, packed MSB first and tiled to the requested length).
xorshift is the engineering payload of the earlier campaigns (64-bit xorshift, little-endian words).
ramp is the payload of the 75 and 4800 conformance rows (conformance_low_high_rates.py): byte i is (i * 37 + 11) & 0xFF.
"""
from __future__ import annotations

_MASK64 = (1 << 64) - 1


def pn11(length: int) -> bytes:
    register = 0x7FF
    out = bytearray()
    byte = 0
    filled = 0
    while len(out) < length:
        bit = register & 1
        feedback = ((register >> 10) ^ (register >> 8)) & 1
        register = ((register << 1) | feedback) & 0x7FF
        byte = ((byte << 1) | bit) & 0xFF
        filled += 1
        if filled == 8:
            out.append(byte)
            byte = 0
            filled = 0
    return bytes(out[:length])


def xorshift(seed: int, length: int) -> bytes:
    state = (seed | 1) & _MASK64
    out = bytearray()
    while len(out) < length:
        state ^= (state << 13) & _MASK64
        state ^= state >> 7
        state ^= (state << 17) & _MASK64
        out += state.to_bytes(8, "little")
    return bytes(out[:length])


def ramp(length: int) -> bytes:
    return bytes((i * 37 + 11) & 0xFF for i in range(length))


def make(kind: str, length: int, seed: int | None = None) -> bytes:
    if kind == "pn11":
        return pn11(length)
    if kind == "ramp":
        return ramp(length)
    if kind == "xorshift":
        if seed is None:
            raise ValueError("xorshift payload needs a seed")
        return xorshift(seed, length)
    raise ValueError(f"unknown payload kind {kind!r}")
