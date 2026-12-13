#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""2G ALE LINK-completion characterization over the pathsim HF channel.

The AWGN link bench (modem_ale_2g_link_bench) answers "how good are we at establishing a
link" for a Gaussian channel. This does the same over the MODIFIED-CCIR fading channels
that MIL-STD-188-141D Table A-II sets the conformance requirement on, using **pathsim** -
the same Watterson instrument the M110 conformance work and the ALE word-recovery campaign
use, so the numbers rest on the accepted channel model, not one invented here.

It reuses the word campaign's proven pipeline (render 8 kHz -> pathsim -> upsample -> rx)
via import, and adds the two things the link layer needs on top of word recovery:

  1. The three real handshake frames (call / response / ack), dumped from the C++ link
     station by `modem_ale_2g_link_bench --dump-handshake`, so the stimulus is the product
     under test.
  2. A per-leg LINK criterion read from the receiver's own reassembly: the leg succeeds
     only if the far station would reassemble the expected destination and origin
     COMPLETELY (and, for the call and response, sees the TIS that invites the next leg) -
     which is exactly what Ale2GLinkStation checks. A link completes only if all three
     legs of that trial survive their independent channel realizations.

Both tools are built in this package's build/bin against installed ModemCore.
This script never opens an audio device.

PathSim boundaries (current composition checks, retained SNR offset, runtime PATH, fading
disabled below 0.1 Hz) are documented in ale_2g_pathsim_campaign.py and handled the same
way here (the qualification report is checked unless --skip-qualification).
"""

from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ale_2g_pathsim_campaign as wc  # noqa: E402  render_8k, read_wav, write_wav, upsample_to_48k, write_raw, run, FS8, FS48, CONDITIONS

LEG_ORDER = ["call", "response", "ack"]


def build_legs(caller: str, callee: str) -> dict:
    """Per leg: (expected destination, expected origin, must-invite-a-response).

    The acknowledgment concludes TWAS, so it needs only the addresses (the responder
    latches on the caller's post-response frame - STD-AMB-002)."""
    return {
        "call": (callee, caller, True),
        "response": (caller, callee, True),
        "ack": (callee, caller, False),
    }


def dump_frames(link_bench: str, caller: str, callee: str, env: dict) -> dict:
    """Get the three handshake frames' tribit symbols from the C++ link station."""
    code, out = wc.run([link_bench, "--dump-handshake", "--caller", caller, "--callee", callee], env)
    if code != 0:
        raise SystemExit("handshake dump failed:\n" + out)
    frames = {}
    for leg in LEG_ORDER:
        match = re.search(rf"^{leg}-symbols:(.*)$", out, re.M)
        if not match:
            raise SystemExit(f"dump missing {leg}-symbols")
        frames[leg] = [int(s) for s in match.group(1).split()]
    return frames


def leg_survives(rx_output: str, expected_dest: str, expected_origin: str, need_tis: bool) -> bool:
    """True iff the receiver reassembled the expected identities completely (the FSM's gate)."""
    to = re.search(r"^\s+to\s+\S+\s+\[([^\]]*)\](\??)", rx_output, re.M)
    frm = re.search(r"^\s+from\s+\S+\s+\[([^\]]*)\](\??)", rx_output, re.M)
    if (to is None) or (frm is None):
        return False
    if (to.group(1) != expected_dest) or (to.group(2) == "?"):
        return False
    if (frm.group(1) != expected_origin) or (frm.group(2) == "?"):
        return False
    if need_tis and ("invites a response" not in rx_output):
        return False
    return True


def run_leg(rx: str, pathsim: str, work: str, env: dict, symbols: list, leg: str, legs: dict, channel: tuple,
            commanded_snr: float, seed: int, engine: str) -> bool:
    stimulus = os.path.join(work, f"{leg}-8k.wav")
    faded = os.path.join(work, f"{leg}-faded-8k.wav")
    raw48 = os.path.join(work, f"{leg}-faded-48k.raw")
    wc.write_wav(stimulus, wc.FS8, wc.render_8k(symbols, 0.5, guard_symbols=4))

    code, output = wc.run(wc.pathsim_command(pathsim, seed, commanded_snr, channel, stimulus, faded), env)
    if code != 0:
        raise SystemExit("pathsim failed:\n" + output)

    rate, samples = wc.read_wav(faded)
    wc.write_raw(raw48, wc.upsample_to_48k(samples, rate))
    code, output = wc.run([rx, raw48, str(wc.FS48), "3", engine], env)
    expected_dest, expected_origin, need_tis = legs[leg]
    return leg_survives(output, expected_dest, expected_origin, need_tis)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="2G ALE link completion over pathsim fading channels")
    parser.add_argument("--core-tools", default=wc.DEFAULT_CORE_TOOLS,
                        help="directory with modem_ale_2g_link_bench and modem_ale_2g_rx (the core's tests/tools build)")
    parser.add_argument("--pathsim", default=wc.DEFAULT_PATHSIM,
                        help="pathsim executable (external/pathsim at b5fa9ae plus external/pathsim-patches, built by you)")
    parser.add_argument("--work", default=os.path.join(wc.ROOT, "build", "ale-link-pathsim"))
    parser.add_argument("--conditions", default="flat,good,poor")
    parser.add_argument("--engine", default="soft")
    parser.add_argument("--caller", default="KG7", help="caller address (Table A-II uses one word / 3 chars)")
    parser.add_argument("--callee", default="ABC", help="callee address (Table A-II uses one word / 3 chars)")
    parser.add_argument("--snr-from", type=float, default=-8.0)
    parser.add_argument("--snr-to", type=float, default=12.0)
    parser.add_argument("--step", type=float, default=2.0)
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--seed-base", type=int, default=1000)
    parser.add_argument("--snr-offset", type=float, default=-0.40,
                        help="retained command offset; not universal measured calibration")
    parser.add_argument("--toolchain-bin", default=os.environ.get("CAMPAIGN_EXTRA_PATH", wc.WINLIBS_DEFAULT))
    parser.add_argument("--qualification", default=wc.DEFAULT_QUALIFICATION,
                        help="current composition report for this executable")
    parser.add_argument("--skip-qualification", action="store_true")
    return parser


def run_trial(arguments, env: dict, rx: str, legs: dict, frames: dict, channel: tuple, snr: float,
              trial: int, leg_fail: dict) -> bool:
    """One handshake: the three legs on independent realizations. False at the first broken leg."""
    commanded = snr + arguments.snr_offset
    for offset, leg in enumerate(LEG_ORDER):
        seed = arguments.seed_base + (trial * 3) + offset
        if not run_leg(rx, arguments.pathsim, arguments.work, env, frames[leg], leg, legs,
                       channel, commanded, seed, arguments.engine):
            leg_fail[leg] += 1
            return False  # a broken leg ends the handshake; later legs never happen
    return True


def main() -> int:
    arguments = build_parser().parse_args()

    link_bench = os.path.join(arguments.core_tools, wc.exe_name("modem_ale_2g_link_bench"))
    rx = os.path.join(arguments.core_tools, wc.exe_name("modem_ale_2g_rx"))
    for tool in (link_bench, rx, arguments.pathsim):
        if not os.path.isfile(tool):
            print("missing: %s" % tool, file=sys.stderr)
            return 2

    # Current binary-bound composition check; SNR remains informational.
    if not arguments.skip_qualification:
        summary, status = wc.check_qualification(arguments.qualification, arguments.pathsim, arguments.snr_offset)
        if summary is None:
            return status

    env = wc.build_environment(arguments.toolchain_bin)
    os.makedirs(arguments.work, exist_ok=True)
    legs = build_legs(arguments.caller, arguments.callee)
    frames = dump_frames(link_bench, arguments.caller, arguments.callee, env)

    print("# 2G ALE LINK completion over pathsim - full A.5.5 handshake, %d trials/point, engine=%s"
          % (arguments.trials, arguments.engine))
    print("# requested SNR labels; actual command = label + %.2f dB offset; not measured delivered SNR"
          % arguments.snr_offset)
    print("# %-9s %8s %10s %8s %8s %8s" % ("condition", "snr_db", "link_rate", "call", "resp", "ack"))

    for condition in [c.strip() for c in arguments.conditions.split(",") if c.strip()]:
        channel = wc.CONDITIONS[condition]
        snr = arguments.snr_from
        while snr <= arguments.snr_to + 1e-9:
            leg_fail = {"call": 0, "response": 0, "ack": 0}
            linked = sum(1 for trial in range(arguments.trials)
                         if run_trial(arguments, env, rx, legs, frames, channel, snr, trial, leg_fail))
            denom = float(arguments.trials)
            print("  %-9s %8.2f %10.4f %8.3f %8.3f %8.3f"
                  % (condition, snr, linked / denom, leg_fail["call"] / denom,
                     leg_fail["response"] / denom, leg_fail["ack"] / denom))
            sys.stdout.flush()
            snr += arguments.step

    return 0


if __name__ == "__main__":
    sys.exit(main())
