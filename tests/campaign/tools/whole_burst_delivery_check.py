#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The whole-burst route's delivery on the burst that showed the fault: 150L moderate 1 dB, seed 60012, smoke-offline-linux.

The trust gate decoded it to 360 octets with a 256-octet cap (the turbo copy's four whole blocks, no EOM) and, before the band-limit
pre-filter, to the turbo copy's 270 octets although the receiver's own copy was exact with its EOM (whole_burst_delivery.hpp). The burst
is rendered with the campaign's own recipe (tests/campaign/lib: the cell's channel, commanded SNR and seed through pathsim_chain), its
sha256 checked against the trust reference, and decoded with the spec's "prod" flags. Checks:
  - the delivered octets never pass the cap;
  - the whole_burst_copy= line follows the rule: the receiver's copy exactly when it alone has an exact EOM;
  - the delivered octets are that copy's (exact payload when the receiver's exact copy is delivered).

usage: whole_burst_delivery_check.py <m110_tx_to_pcm> <pathsim_chain> <m110_app_decode> [--keep DIR]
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

CAMPAIGN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CAMPAIGN))
from lib import channel, payloads, spec as specmod, tools  # noqa: E402

SPEC = CAMPAIGN / "specs" / "smoke-offline-linux.json"
REFERENCE = CAMPAIGN / "specs" / "trust-reference-linux.json"
CELL, SEED = "150L-mod-1dB", 60012


def field(pattern: str, text: str) -> str | None:
    match = re.search(pattern, text, re.M)
    return match.group(1) if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tx", type=Path)
    parser.add_argument("pathsim_chain", type=Path)
    parser.add_argument("app_decode", type=Path)
    parser.add_argument("--keep", type=Path, default=None, help="keep the render and the decoder log here")
    args = parser.parse_args()

    spec, _ = specmod.load(SPEC)
    cell = next(c for c in spec["cells"] if c["id"] == CELL)
    decoder = next(d for d in spec["decoders"] if d["name"] == "prod")
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    expected_sha = next(b["render_sha256"] for b in reference["bursts"] if b["cell"] == CELL and b["seed"] == SEED)
    payload = payloads.make(cell["payload"]["kind"], cell["payload"]["bytes"])
    cap = len(payload)

    failures: list[str] = []
    with tempfile.TemporaryDirectory() as scratch:
        work = args.keep if args.keep is not None else Path(scratch)
        work.mkdir(parents=True, exist_ok=True)
        found = {"tx": {"path": args.tx}, "channel": {"path": args.pathsim_chain}}
        clean = channel.prepare_clean(found, "pathsim_chain", cell, payload, work / "clean")
        render = work / f"{CELL}-{SEED}-48k.wav"
        channel.render(found, "pathsim_chain", cell, clean, SEED, render, work / "scratch")
        render_sha = tools.sha256_file(render)
        if render_sha != expected_sha:
            failures.append(f"render sha256 {render_sha} is not the trust reference's {expected_sha} (channel tool or recipe changed)")

        command = [str(args.app_decode), str(render), "--expect-file", str(clean["payload"]), "--single-burst", *decoder["args"],
                   "--maximum-payload-octets", str(cap)]
        output = subprocess.run(command, capture_output=True, text=True, check=False).stdout
        if args.keep is not None:
            (work / "decode.log").write_text(output, encoding="utf-8")

    copy = field(r"whole_burst_copy=(\w+)", output)
    turbo_exact = field(r"turbo_exact_eom=(\d)", output)
    stream_exact = field(r"stream_exact_eom=(\d)", output)
    received = field(r"received_bytes=(\d+)", output)
    exact = field(r"exact_payload=(\w+)", output)
    if received is None:
        failures.append("the decoder printed no exact_payload= line")
    elif int(received) > cap:
        failures.append(f"delivered {received} octets past the {cap}-octet cap")
    if copy is None or turbo_exact is None or stream_exact is None:
        failures.append("the decoder printed no whole_burst_copy= line (the turbo route did not run, or the decoder predates the rule)")
    else:
        wanted = "stream" if stream_exact == "1" and turbo_exact == "0" else "turbo"
        if copy != wanted:
            failures.append(f"delivered the {copy} copy; the rule gives {wanted} (turbo_exact_eom={turbo_exact} stream_exact_eom={stream_exact})")
        if copy == "stream" and exact != "yes":
            failures.append("the receiver's exact copy was delivered but the payload is not exact")

    print(f"whole_burst_delivery_check: {CELL} seed {SEED}: copy={copy} turbo_exact_eom={turbo_exact} stream_exact_eom={stream_exact} "
          f"received_bytes={received} exact_payload={exact}")
    for failure in failures:
        print(f"FAILED: {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
