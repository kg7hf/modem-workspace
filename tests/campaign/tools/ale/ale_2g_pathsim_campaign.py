#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""2G ALE receiver characterization over the pathsim HF channel.

Uses **pathsim** - the same Watterson-channel instrument the M110 conformance work
uses - so ALE fading numbers are directly comparable with the rest of the program
instead of resting on a channel model invented here.

PathSim is a GPL-3 executable invoked as an offline instrument. Build the public
waveform-generator channel-sim pathsim_ref target and pass --pathsim explicitly.
The maintained receiver, word bench, link bench and frame dump tools are built in
this package's build/bin against installed ModemCore. See README.md for the build.

modem_ale_2g_tx_live is only ever run here with --dump, which prints the frame and plays no
audio. This script never opens an audio device.

Pipeline, per trial::

    modem_ale_2g_tx_live ... --dump     -> frame words + tribit symbols
    render 8 kHz WAV (here, in Python)  -> pathsim input
    pathsim --seed --snr --spread ...   -> faded + noisy 8 kHz WAV
    upsample x6 -> 48 kHz raw int16     -> modem_ale_2g_rx
    compare decoded words to the frame  -> recovery / spurious

Rendering the stimulus here rather than in C++ keeps WAV writing out of the tools
(see the shared PCM/WAV item in the reuse analysis) and doubles as an independent
check of the C++ modulator: both must produce the same tones from the same tribits.

INSTRUMENT HAZARDS - all of these have bitten this program; see the predecessor
M110-modem tree, docs/process/M110-conformance-prescreen-runbook.md section 3 and
docs/process/M110-VVPA-001 revisions 0.11-0.20:

1. **Measured composition, not a revision label.** Run ``qualify_pathsim.py`` on the
   exact executable used here. Its fixed probes check two-path power balance,
   power variation and trace-to-PCM agreement. The report is bound to that binary.
   It does not certify a Rayleigh distribution, Doppler spectrum or channel standard.
   The predecessor's historical rev-5 report has not been recovered.
2. **Retained SNR convention.** ``--snr-offset -0.40`` remains the default. The new
   qualifier separately reports a current direct-tone SNR measurement and residual.
   That measurement does not calibrate every fading condition or SNR point. Campaign
   SNR labels remain requested targets; the actual command and offset are recorded.
3. **Fading is disabled below 0.1 Hz spread.** Asking for a slower Doppler does not
   produce an arbitrarily long fade - it produces no fading at all.
4. **A shared seed does not guarantee an identical realization across different
   generator modes** - turning the noise option on or off changes random-number
   consumption. Paired comparisons must reuse the same input WAV and the same flags,
   which is what this script does when it sweeps engines.
5. **WinLibs on PATH first**, or pathsim silently loads a shadowing libstdc++ and
   produces WRONG fading. ``--toolchain-bin`` handles it (it defaults to
   CAMPAIGN_EXTRA_PATH when that is set, else the WinLibs location below).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qualify_pathsim import validate_report

FS8 = 8000
FS48 = 48000
SAMPLES_PER_SYMBOL_8K = FS8 // 125  # 64, exact
TONE_FOR_TRIBIT = [750, 1000, 1500, 1250, 2500, 2250, 1750, 2000]

# tests/campaign/tools/ale -> the workspace root, four levels up.
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".."))
DEFAULT_CORE_TOOLS = os.path.join(ROOT, "build", "bin")
DEFAULT_ALE_TOOLS = os.path.join(ROOT, "build", "bin")
DEFAULT_PATHSIM = os.path.join(ROOT, "build", "pathsim", "pathsim.exe")
DEFAULT_QUALIFICATION = os.path.join(ROOT, "build", "pathsim-qualification", "qualification-report.json")

WINLIBS_DEFAULT = ""

CONDITIONS = {
    # name: (spread_hz, delay2_ms, spread2_hz) - CCIR/ITU-R F.1487 style two-path points
    "flat": (0.0, 0.0, 0.0),
    "good": (0.1, 0.5, 0.1),
    "moderate": (0.5, 1.0, 0.5),
    "poor": (1.0, 2.0, 1.0),
}


def exe_name(name: str) -> str:
    """The platform's executable file name for a tool."""
    return name + ".exe" if os.name == "nt" and not name.lower().endswith(".exe") else name


def render_8k(symbols: list[int], amplitude: float, guard_symbols: int) -> list[float]:
    """Render tribits as 8 kHz audio, matching the C++ renderer exactly.

    Each ALE tone closes a whole number of cycles in one 8 ms symbol at 8 kHz too
    (750 Hz -> 6 cycles in 64 samples), so every symbol starts at cosine phase 0 - a
    maximum with zero slope - exactly as A.5.1.2 requires and as tone_synth.cpp does.
    """
    guard = [0.0] * (guard_symbols * SAMPLES_PER_SYMBOL_8K)
    out = list(guard)
    for tribit in symbols:
        cycles = TONE_FOR_TRIBIT[tribit] * SAMPLES_PER_SYMBOL_8K // FS8
        step = 2.0 * math.pi * cycles / SAMPLES_PER_SYMBOL_8K
        out.extend(amplitude * math.cos(step * n) for n in range(SAMPLES_PER_SYMBOL_8K))
    out.extend(guard)
    return out


def write_wav(path: str, rate: int, samples: list[float]) -> None:
    pcm = b"".join(struct.pack("<h", max(-32768, min(32767, int(round(s * 32767.0))))) for s in samples)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)


def read_wav(path: str) -> tuple[int, list[float]]:
    with wave.open(path, "rb") as handle:
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    values = struct.unpack("<%dh" % (len(frames) // 2), frames)
    return rate, [v / 32768.0 for v in values]


def upsample_to_48k(samples: list[float], rate: int) -> list[float]:
    """Integer-factor linear interpolation, matching modem_ale_2g_rx's own ingest."""
    factor = FS48 // rate
    if factor <= 1:
        return list(samples)
    out = []
    count = len(samples)
    for index in range(count * factor):
        base = index // factor
        frac = (index % factor) / factor
        current = samples[base]
        nxt = samples[base + 1] if (base + 1) < count else current
        out.append(current + (nxt - current) * frac)
    return out


def write_raw(path: str, samples: list[float]) -> None:
    with open(path, "wb") as handle:
        handle.write(b"".join(struct.pack("<h", max(-32768, min(32767, int(round(s * 32767.0)))))
                              for s in samples))


def run(command: list[str], env: dict[str, str]) -> tuple[int, str]:
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git_commit(directory: str, env: dict[str, str]) -> str | None:
    code, out = run(["git", "-C", directory, "rev-parse", "HEAD"], env)
    return out.strip() if code == 0 else None


def check_qualification(path: str, executable: str, offset: float = -0.40) -> tuple[dict | None, int]:
    """Require the current executable's fixed composition checks, not calibration."""
    try:
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle)
        summary = validate_report(report, executable, offset)
    except (OSError, KeyError, ValueError, TypeError, IndexError) as error:
        print("REFUSING: current PathSim composition report is invalid (%s). "
              "Run qualify_pathsim.py; --skip-qualification is exploratory only." % error, file=sys.stderr)
        return None, 2
    print("# instrument: current two-path composition checks passed; SNR is informational")
    summary["report"] = os.path.abspath(path)
    return summary, 0


def build_environment(toolchain_bin: str) -> dict[str, str]:
    """The child-process environment, WinLibs first on PATH (hazard 5)."""
    env = dict(os.environ)
    if toolchain_bin and os.path.isdir(toolchain_bin):
        env["PATH"] = toolchain_bin + os.pathsep + env.get("PATH", "")
    else:
        print("WARNING: WinLibs runtime not found; pathsim may load a shadowing libstdc++ "
              "and produce SILENTLY WRONG fading. Pass --toolchain-bin.", file=sys.stderr)
    return env


def dump_sounding(tx: str, address: str, words: int, env: dict[str, str]) -> tuple[list[int], list[int]] | None:
    """The sounding's words and tribits from the real C++ transmitter (--dump plays nothing).

    The stimulus is the product under test, not a Python imitation. None when the dump fails.
    """
    code, output = run([tx, "sound", address, str(words), "0", "--dump"], env)
    if code != 0:
        print("frame dump failed:\n" + output, file=sys.stderr)
        return None
    word_values = [int(w, 16) for w in re.search(r"^words:(.*)$", output, re.M).group(1).split()]
    symbols = [int(s) for s in re.search(r"^symbols:(.*)$", output, re.M).group(1).split()]
    return word_values, symbols


def pathsim_command(pathsim: str, seed: int, commanded: float, channel: tuple[float, float, float],
                    source: str, destination: str) -> list[str]:
    spread, delay2, spread2 = channel
    command = [pathsim, "--seed", str(seed), "--snr", str(commanded)]
    if spread > 0.0 or delay2 > 0.0:
        command += ["--spread", str(spread), "--delay2", str(delay2), "--spread2", str(spread2)]
    return command + [source, destination]


def score_trial(words: list[int], decoded: list[int]) -> tuple[int, int]:
    """(recovered, spurious): each decoded word matches one transmitted word at most once."""
    remaining = list(words)
    recovered = spurious = 0
    for value in decoded:
        if value in remaining:
            remaining.remove(value)
            recovered += 1
        else:
            spurious += 1
    return recovered, spurious


def write_provenance(arguments, env: dict[str, str], words: list[int], stimulus: str,
                     qualification_summary: dict | None, binaries: tuple) -> str:
    """Self-manifesting like the M110 campaign: a sealed bundle can be CHECKED rather than trusted.

    Records every binary's hash, the instrument's qualification, the SNR offset and the seed block.
    """
    provenance = {
        "started_utc": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "argv": list(sys.argv),
        "workspace_commit": git_commit(ROOT, env),
        "core_commit": None,  # Installed package identity is not a source checkout; binary hashes follow.
        "snr_offset_db": arguments.snr_offset,
        "seed_base": arguments.seed_base,
        "trials": arguments.trials,
        "conditions": arguments.conditions,
        "engines": arguments.engines,
        "frame_words": ["0x%06X" % w for w in words],
        "stimulus_wav": os.path.abspath(stimulus),
        "stimulus_wav_sha256": file_sha256(stimulus),
        "pathsim_qualification": qualification_summary,
        "binaries": {name: {"path": os.path.abspath(path), "sha256": file_sha256(path)}
                     for name, path in binaries},
    }
    path = os.path.join(arguments.work, "provenance.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(provenance, handle, indent=2)
        handle.write("\n")
    return path


class Campaign:
    """One run's fixed context: the tools, the environment, the stimulus and the work files."""

    def __init__(self, arguments, env: dict[str, str], rx: str, words: list[int], stimulus: str, trials_log):
        self.arguments = arguments
        self.env = env
        self.rx = rx
        self.words = words
        self.stimulus = stimulus
        self.trials_log = trials_log
        self.faded = os.path.join(arguments.work, "faded-8k.wav")
        self.raw48 = os.path.join(arguments.work, "faded-48k.raw")

    def run_trial(self, condition: str, engine: str, snr: float, trial: int) -> list[int] | None:
        """One faded realization decoded; the decoded words, or None when pathsim fails."""
        arguments = self.arguments
        seed = arguments.seed_base + trial
        commanded = snr + arguments.snr_offset
        command = pathsim_command(arguments.pathsim, seed, commanded, CONDITIONS[condition],
                                  self.stimulus, self.faded)
        code, output = run(command, self.env)
        if code != 0:
            print("pathsim failed:\n" + output, file=sys.stderr)
            return None
        rate, samples = read_wav(self.faded)
        write_raw(self.raw48, upsample_to_48k(samples, rate))
        code, output = run([self.rx, self.raw48, str(FS48), "3", engine], self.env)
        decoded = [int(m, 16) for m in re.findall(r"word=0x([0-9A-Fa-f]+)", output)]
        self.trials_log.write(json.dumps({
            "condition": condition, "engine": engine, "snr_db": snr,
            "commanded_snr_db": commanded, "seed": seed,
            "decoded": ["0x%06X" % v for v in decoded],
        }) + "\n")
        return decoded

    def run_point(self, condition: str, engine: str, snr: float) -> bool:
        """All trials at one (condition, engine, SNR) point, then its result line. False when a render failed."""
        transmitted = recovered = spurious = 0
        for trial in range(self.arguments.trials):
            decoded = self.run_trial(condition, engine, snr, trial)
            if decoded is None:
                return False
            transmitted += len(self.words)
            trial_recovered, trial_spurious = score_trial(self.words, decoded)
            recovered += trial_recovered
            spurious += trial_spurious
        rate_recovered = (recovered / transmitted) if transmitted else 0.0
        print("  %-9s %-6s %8.2f %10.4f %10.4f %10d"
              % (condition, engine, snr, rate_recovered, 1.0 - rate_recovered, spurious))
        sys.stdout.flush()
        return True

    def sweep(self) -> int:
        arguments = self.arguments
        for condition in [c.strip() for c in arguments.conditions.split(",") if c.strip()]:
            for engine in [e.strip() for e in arguments.engines.split(",") if e.strip()]:
                snr = arguments.snr_from
                while snr <= arguments.snr_to + 1e-9:
                    if not self.run_point(condition, engine, snr):
                        return 1
                    snr += arguments.step
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--core-tools", default=DEFAULT_CORE_TOOLS,
                        help="directory with modem_ale_2g_rx (the core's tests/tools build)")
    parser.add_argument("--ale-tools", default=DEFAULT_ALE_TOOLS,
                        help="directory with offline modem_ale_2g_tx_live (build/bin)")
    parser.add_argument("--pathsim", default=DEFAULT_PATHSIM,
                        help="pathsim executable (external/pathsim at b5fa9ae plus external/pathsim-patches, built by you)")
    parser.add_argument("--work", default=os.path.join(ROOT, "build", "ale-pathsim"))
    parser.add_argument("--conditions", default="flat,good,moderate,poor")
    parser.add_argument("--engines", default="hard,soft")
    parser.add_argument("--snr-from", type=float, default=-8.0)
    parser.add_argument("--snr-to", type=float, default=12.0)
    parser.add_argument("--step", type=float, default=2.0)
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--words", type=int, default=4)
    parser.add_argument("--address", default="KG7")
    parser.add_argument("--seed-base", type=int, default=60000,
                        help="60000 = tuning block. Re-run with 61000 for the independent HELD-OUT "
                             "block; a result that only holds on the tuning block is a rare-tail regression.")
    parser.add_argument("--toolchain-bin", default=os.environ.get("CAMPAIGN_EXTRA_PATH", WINLIBS_DEFAULT))
    parser.add_argument("--snr-offset", type=float, default=-0.40,
                        help="retained offset added to commanded SNR (not universal measured calibration); "
                             "pass 0 only for a raw engineering screen")
    parser.add_argument("--qualification", default=DEFAULT_QUALIFICATION,
                        help="current composition report for this executable; checked unless --skip-qualification")
    parser.add_argument("--skip-qualification", action="store_true")
    return parser


def main() -> int:
    arguments = build_parser().parse_args()

    qualification_summary = None
    if not arguments.skip_qualification:
        qualification_summary, status = check_qualification(arguments.qualification, arguments.pathsim, arguments.snr_offset)
        if qualification_summary is None:
            return status

    env = build_environment(arguments.toolchain_bin)
    os.makedirs(arguments.work, exist_ok=True)
    tx = os.path.join(arguments.ale_tools, exe_name("modem_ale_2g_tx_live"))
    rx = os.path.join(arguments.core_tools, exe_name("modem_ale_2g_rx"))
    for tool in (tx, rx, arguments.pathsim):
        if not os.path.isfile(tool):
            print("missing: %s" % tool, file=sys.stderr)
            return 2

    dumped = dump_sounding(tx, arguments.address, arguments.words, env)
    if dumped is None:
        return 1
    words, symbols = dumped

    stimulus = os.path.join(arguments.work, "stimulus-8k.wav")
    write_wav(stimulus, FS8, render_8k(symbols, 0.5, guard_symbols=4))
    binaries = (("modem_ale_2g_tx_live", tx), ("modem_ale_2g_rx", rx), ("pathsim", arguments.pathsim))
    provenance_path = write_provenance(arguments, env, words, stimulus, qualification_summary, binaries)

    print("# 2G ALE over pathsim - %d words (%s), %d trials/point, requested SNR labels"
          % (len(words), arguments.address, arguments.trials))
    print("# actual command = label + %.2f dB offset; labels are not measured delivered SNR" % arguments.snr_offset)
    print("# %-9s %-6s %8s %10s %10s %10s" % ("condition", "engine", "snr_db", "recovery", "wer", "spurious"))

    with open(os.path.join(arguments.work, "trials.jsonl"), "w", encoding="utf-8") as trials_log:
        status = Campaign(arguments, env, rx, words, stimulus, trials_log).sweep()
    if status == 0:
        print("# provenance: %s" % provenance_path)
    return status


if __name__ == "__main__":
    sys.exit(main())
