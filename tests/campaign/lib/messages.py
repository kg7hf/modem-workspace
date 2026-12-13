# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Splitting a terminal's receive stream into messages, and scoring each message against its own reference (stdlib only).

A host reports a message as a DCD interval: STATUS:RX:<rate> when the carrier is detected, STATUS:RX:NO DCD when it is released, and the decoded octets arrive on the data port in between
(a gap repair delivers its octets before the NO DCD that closes the message). A runner records every status line and every data chunk with the time it arrived on one clock; this module
turns that event list into one window per message, so that two bursts in one capture can be scored separately: "each message's DCD-to-NO-DCD payload against its own reference".
"""
from __future__ import annotations

LATE_SECONDS = 2.0     # octets arriving this soon after a NO DCD still belong to the message that just closed (and are reported as late)


def byte_errors(got: bytes, want: bytes) -> int:
    """Differing bytes in the overlap plus every missing or extra byte."""
    overlap = min(len(got), len(want))
    return sum(1 for a, b in zip(got[:overlap], want[:overlap]) if a != b) + abs(len(got) - len(want))


def assign_messages(events: list[tuple[float, str, object]]) -> tuple[list[dict], bytes]:
    """events: (seconds, kind, payload) in arrival order; kind is 'rx' (DCD on), 'nodcd' (DCD off) or 'data' (payload = the bytes).

    Returns (windows, orphan_bytes). A window is {'on', 'off', 'data', 'late_bytes'}; a DCD-on while a window is still open closes that window at that moment (the next burst began first).
    Octets with no open window go to the window that closed at most LATE_SECONDS earlier (counted in late_bytes), otherwise to the orphans.
    """
    windows: list[dict] = []
    orphans = bytearray()
    current: dict | None = None
    for seconds, kind, payload in events:
        if kind == "rx":
            if current is not None:
                current["off"] = seconds
            current = {"on": seconds, "off": None, "data": bytearray(), "late_bytes": 0}
            windows.append(current)
        elif kind == "nodcd":
            if current is not None:
                current["off"] = seconds
                current = None
        elif kind == "data":
            chunk = bytes(payload)  # type: ignore[arg-type]
            if current is not None:
                current["data"].extend(chunk)
            elif windows and windows[-1]["off"] is not None and seconds - windows[-1]["off"] <= LATE_SECONDS:
                windows[-1]["data"].extend(chunk)
                windows[-1]["late_bytes"] += len(chunk)
            else:
                orphans.extend(chunk)
    return windows, bytes(orphans)


def score_messages(windows: list[dict], references: list[bytes]) -> dict:
    """One entry per expected message, in order; windows beyond the expected ones are counted as extra."""
    scored = []
    for index, reference in enumerate(references):
        window = windows[index] if index < len(windows) else None
        got = bytes(window["data"]) if window else b""
        scored.append({"message": index, "dcd_on_s": window["on"] if window else None, "dcd_off_s": window["off"] if window else None, "bytes": len(got),
                       "byte_errors": byte_errors(got, reference), "exact": got == reference, "late_bytes": window["late_bytes"] if window else 0})
    return {"messages": scored, "extra_windows": max(0, len(windows) - len(references)), "windows": len(windows)}
