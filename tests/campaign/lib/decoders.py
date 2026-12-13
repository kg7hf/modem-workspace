# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Offline decode with the campaign decoder (m110_app_decode and its relatives) and parsing of its report. Stdlib only."""
from __future__ import annotations

import re
from pathlib import Path

from . import score, tools


def parse_report(output: str, expected_mode: str) -> dict:
    """The fields the campaigns used: burst count, mode check, and the delivered copy: its payload bytes, its EOM and the decoder's exact flag.

    The delivered copy is the first verdict the decoder prints (the lines that begin payload_hex=, eom= and exact_payload= once indented: one set per
    burst, the first burst's under --single-burst; the two_pass_payload lines of --two-pass are the passes, not the delivery). A longer copy printed later (another burst, an alternate) is not the one delivered first, so it is never scored."""
    trial = {"bursts": 0, "mode_ok": False, "eom": False, "decoder_exact": False, "payload_hex": "", "acquired_modes": []}
    seen = {"payload": False, "eom": False, "exact": False}
    burst_ids: set[str] = set()
    for line in output.splitlines():
        if line.startswith("burst="):
            # A burst counts once by its number: the live receiver prints its begin line and, later, a "burst=<n> close ..." line.
            burst_id = line.split(None, 1)[0]
            if burst_id not in burst_ids:
                burst_ids.add(burst_id)
                trial["bursts"] += 1
            match = re.search(r"mode=(\S+)", line)
            if match:
                trial["acquired_modes"].append(match.group(1))
                if match.group(1) == expected_mode:
                    trial["mode_ok"] = True
        verdict = line.lstrip()
        match = re.match(r"payload_hex=([0-9a-fA-F]*)", verdict)
        if match and not seen["payload"]:
            seen["payload"] = True
            trial["payload_hex"] = match.group(1)
        match = re.match(r"eom=(found|not-found)", verdict)
        if match and not seen["eom"]:
            seen["eom"] = True
            trial["eom"] = match.group(1) == "found"
        match = re.match(r"exact_payload=(\w+)", verdict)
        if match and not seen["exact"]:
            seen["exact"] = True
            trial["decoder_exact"] = match.group(1) == "yes"
    return trial


def decode(found: dict, decoder: dict, wav: Path, payload_path: Path, payload: bytes, expected_mode: str, log_dir: Path | None, tag: str,
           maximum_payload_octets: int | None = None) -> dict:
    """The decoder's payload cap is the payload length unless the spec sets maximum_payload_octets (the governed Table specs set 4096, the decoder's own default, so a run-on burst shows as extra bytes)."""
    cap = len(payload) if maximum_payload_octets is None else maximum_payload_octets
    role = decoder.get("tool", "decode")
    command = [found[role]["path"], wav, "--expect-file", payload_path, "--single-burst", *decoder["args"]]
    if role == "decode":                                     # the whole-block reference decoder (rx_decode) has no payload cap option; the cap belongs to the app decoder
        command += ["--maximum-payload-octets", str(cap)]
    code, output = tools.run(command)
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / f"{tag}.{decoder['name']}.log").write_text(output, encoding="utf-8", errors="replace")
    report = parse_report(output, expected_mode)
    received = bytes.fromhex(report["payload_hex"]) if len(report["payload_hex"]) % 2 == 0 else b""
    errors, compared, missing = score.bit_errors(payload, received)
    return {"decoder": decoder["name"], "exit": code, "exact": report["decoder_exact"], "exact_bytes": received == payload, "bytes": len(received), "bit_errors": errors,
            "compared_bits": compared, "missing_bytes": missing, "extra_bytes": score.extra_bytes(payload, received), "eom": report["eom"], "bursts": report["bursts"],
            "mode_ok": report["mode_ok"]}
