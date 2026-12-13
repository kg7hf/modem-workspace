#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""2G ALE receiver characterization under CW, impulse, fade and sample-slip.

Complements the pathsim campaign. pathsim provides Watterson multipath fading and
AWGN; **signal-lab** from the public waveform-generator provides the additional
impairments: a CW
carrier, impulse noise, scripted fades of a commanded depth and duration, and sample
slips. Together they cover the impairment set the implementation plan calls for.

CW IS THE ONE THAT MATTERS MOST HERE, and the plan says so: *"CW deserves special
emphasis because it may overlap an FSK tone."* This receiver decides each symbol from
eight Goertzel tone energies, so a carrier sitting exactly on one of the eight ALE tones
(750, 1000, 1250, 1500, 1750, 2000, 2250, 2500 Hz) does not merely add noise - it makes
that one bin permanently strong and biases every symbol toward its tribit. A carrier
placed BETWEEN tones lands in no bin and should be far less damaging. Sweeping on-tone
against off-tone measures exactly that asymmetry, which is specific to M-ary FSK and has
no equivalent in the M110 serial-tone work.

signal-lab runs natively at 48 kHz, so the ALE stimulus goes in at its own rate with no
resampling anywhere in the chain.

Pass the public waveform-generator checkout using --generator. This script
invokes its renderer with -B and writes no files inside that checkout.
The receiver and frame-dump tool come from this package's build/bin. The frame
is generated using --dump; no audio device is opened.

Pipeline per point::

    modem_ale_2g_tx_live ... --dump  -> frame words + tribit symbols
    render 48 kHz WAV (here)         -> clean source
    render_scenario.py               -> impaired WAV + JSON sidecar
    wav_to_raw (here)                -> little-endian int16 mono (the lab writes PCM24)
    modem_ale_2g_rx                  -> decoded words
    compare to the frame             -> recovery / spurious
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import struct
import subprocess
import sys
import wave

FS = 48000
SAMPLES_PER_SYMBOL = FS // 125  # 384, exact
TONE_FOR_TRIBIT = [750, 1000, 1500, 1250, 2500, 2250, 1750, 2000]
ALE_TONES = [750, 1000, 1250, 1500, 1750, 2000, 2250, 2500]

# tests/campaign/tools/ale -> the workspace root, four levels up.
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".."))

WINLIBS_DEFAULT = ""


def exe_name(name: str) -> str:
    """The platform's executable file name for a tool."""
    return name + ".exe" if os.name == "nt" and not name.lower().endswith(".exe") else name


def render_48k(symbols: list[int], amplitude: float, guard_symbols: int) -> list[float]:
    """Render tribits at 48 kHz, matching tone_synth.cpp exactly.

    Every ALE tone closes a whole number of cycles in one 8 ms symbol at 48 kHz, so each
    symbol starts at cosine phase 0 - a maximum with zero slope, as A.5.1.2 requires.
    """
    guard = [0.0] * (guard_symbols * SAMPLES_PER_SYMBOL)
    out = list(guard)
    for tribit in symbols:
        cycles = TONE_FOR_TRIBIT[tribit] * SAMPLES_PER_SYMBOL // FS
        step = 2.0 * math.pi * cycles / SAMPLES_PER_SYMBOL
        out.extend(amplitude * math.cos(step * n) for n in range(SAMPLES_PER_SYMBOL))
    out.extend(guard)
    return out


def write_wav(path: str, samples: list[float]) -> None:
    pcm = b"".join(struct.pack("<h", max(-32768, min(32767, int(round(s * 32767.0))))) for s in samples)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(FS)
        handle.writeframes(pcm)


WAVE_FORMAT_PCM = 1
WAVE_FORMAT_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
INT16_MIN = -32768
INT16_MAX = 32767


def riff_chunks(blob: bytes) -> dict[bytes, bytes]:
    """The body of each RIFF chunk after the 12-byte header, first occurrence of an id wins.

    A chunk body is padded to an even length. A size that runs past the end of the file
    (a streamed or cut-off data chunk) yields what is there.
    """
    chunks: dict[bytes, bytes] = {}
    offset = 12
    while offset + 8 <= len(blob):
        chunk_id, size = struct.unpack_from("<4sI", blob, offset)
        body = offset + 8
        chunks.setdefault(chunk_id, blob[body:body + size])
        offset = body + size + (size & 1)
    return chunks


def read_wav(path: str) -> tuple[int, int, int, int, bytes]:
    """(format tag, channels, sample rate, bits per sample, data bytes) of a WAV file.

    The wave module refuses format tag 3 (IEEE float), so the chunks are read here. For
    WAVE_FORMAT_EXTENSIBLE the tag is the first field of the sub-format GUID.
    """
    with open(path, "rb") as handle:
        blob = handle.read()
    if blob[0:4] != b"RIFF" or blob[8:12] != b"WAVE":
        raise SystemExit("%s: not a RIFF/WAVE file" % path)
    chunks = riff_chunks(blob)
    fmt, data = chunks.get(b"fmt "), chunks.get(b"data")
    if fmt is None or len(fmt) < 16 or data is None:
        raise SystemExit("%s: WAV file without a usable fmt chunk and data chunk" % path)
    tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == WAVE_FORMAT_EXTENSIBLE and len(fmt) >= 26:
        (tag,) = struct.unpack_from("<H", fmt, 24)
    return tag, channels, rate, bits, data


def channel_zero(data: bytes, width: int, channels: int) -> bytes:
    """The bytes of channel 0 from interleaved frames; a trailing partial frame is dropped."""
    frame = width * channels
    count = len(data) // frame
    out = bytearray(count * width)
    for lane in range(width):
        out[lane::width] = data[lane:count * frame:frame]
    return bytes(out)


def pack_int16(samples: list[int]) -> bytes:
    return struct.pack("<%dh" % len(samples), *samples)


def pcm16_to_int16(raw: bytes) -> bytes:
    return raw


def pcm24_to_int16_sample(sample: int) -> int:
    """One signed 24-bit sample at 16 bits: divide by 256 rounding half to even, then clip."""
    quotient, remainder = divmod(sample, 256)  # floor division, remainder 0..255
    if remainder > 128 or (remainder == 128 and quotient & 1):
        quotient += 1
    return max(INT16_MIN, min(INT16_MAX, quotient))


def pcm24_to_int16(raw: bytes) -> bytes:
    """Little-endian signed 24-bit samples to little-endian int16."""
    count = len(raw) // 3
    # Each sample goes into the top three bytes of an int32, so the sign extends for free
    # and the int32 holds sample * 256 exactly.
    padded = bytearray(4 * count)
    padded[1::4] = raw[0::3]
    padded[2::4] = raw[1::3]
    padded[3::4] = raw[2::3]
    shifted = struct.unpack("<%di" % count, padded)
    return pack_int16([pcm24_to_int16_sample(value >> 8) for value in shifted])


def float32_to_int16(raw: bytes) -> bytes:
    """Little-endian float32 in [-1, 1] to int16: scale by 32767, round half to even, clip."""
    values = struct.unpack("<%df" % (len(raw) // 4), raw)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("float WAV holds a sample that is NaN or infinite")
    return pack_int16([max(INT16_MIN, min(INT16_MAX, round(value * 32767.0))) for value in values])


# (format tag, bits per sample) -> conversion of one channel's samples to little-endian int16.
SAMPLE_CONVERTERS = {
    (WAVE_FORMAT_PCM, 16): pcm16_to_int16,
    (WAVE_FORMAT_PCM, 24): pcm24_to_int16,
    (WAVE_FORMAT_FLOAT, 32): float32_to_int16,
}


def wav_to_raw(src: str, dst: str, expected_rate_hz: int = FS) -> None:
    """Convert a WAV to the raw little-endian int16 mono file modem_ale_2g_rx reads.

    Accepted: PCM 16-bit (passed through), PCM 24-bit (divided by 256, rounded half to
    even, clipped) and 32-bit float (scaled by 32767, rounded half to even, clipped).
    More than one channel takes channel 0 and says so on stderr. Any other format exits
    with a message that names the file, the format tag and the bits per sample; bytes of
    an unknown format are never copied, because the receiver would read them as int16
    and score every case as a miss. A sample rate other than expected_rate_hz, the rate
    handed to modem_ale_2g_rx as its second argument, exits naming the file and both
    rates: the receiver trusts that argument and does not resample.
    """
    tag, channels, rate, bits, data = read_wav(src)
    convert = SAMPLE_CONVERTERS.get((tag, bits))
    if convert is None or channels < 1:
        raise SystemExit("%s: unsupported WAV format (format tag %d, %d bits per sample, %d channels); "
                         "accepted: PCM 16-bit, PCM 24-bit, 32-bit float" % (src, tag, bits, channels))
    if rate != expected_rate_hz:
        raise SystemExit("%s: sample rate %d Hz, expected %d Hz (the rate modem_ale_2g_rx is told)"
                         % (src, rate, expected_rate_hz))
    if channels > 1:
        print("%s: %d channels, using channel 0 only" % (src, channels), file=sys.stderr)
    try:
        samples = convert(channel_zero(data, bits // 8, channels))
    except ValueError as error:
        raise SystemExit("%s: %s" % (src, error)) from error
    with open(dst, "wb") as handle:
        handle.write(samples)


def run(command: list[str], env: dict[str, str]) -> tuple[int, str]:
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def cw_cases() -> list[tuple[str, list[dict]]]:
    # On-tone vs off-tone is the comparison that matters for M-ary FSK. The sweep
    # runs well past the point where the unprotected receiver collapsed (C/I 0 dB)
    # so that the surviving limit is measured rather than merely "better".
    cases = []
    for frequency in (1750, 1875):
        for ci in (6, 0, -6, -12, -20, -30):
            where = "on-tone" if frequency in ALE_TONES else "off-tone"
            cases.append((f"cw {frequency}Hz {where} C/I{ci:+d}",
                          [{"type": "cw", "frequency_hz": frequency, "ci_db": ci}]))
    return cases


def cw_offset_cases() -> list[tuple[str, list[dict]]]:
    # A carrier need not land on a tone centre. The Goertzel window is 384 samples,
    # so its bins are 125 Hz apart and the tones sit every 250 Hz - two bins apart.
    # A carrier between bins is not orthogonal to the window and smears across
    # several of them, which is the case the per-tone estimate is least suited to:
    # it can no longer be attributed to one bin. Offsets here walk from a tone
    # centre (1750) out to the midpoint between two tones (1875).
    cases = []
    for frequency in (1750, 1781, 1812, 1844, 1875):
        offset = frequency - 1750
        cases.append((f"cw {frequency}Hz (+{offset}Hz off tone) C/I+0",
                      [{"type": "cw", "frequency_hz": frequency, "ci_db": 0}]))
    return cases


def cw_multi_cases() -> list[tuple[str, list[dict]]]:
    # Two and three simultaneous carriers. The background estimate takes the median
    # of the eight per-tone floors as its idea of the common floor, which stays
    # accurate while at most three tones are occupied - this is where that claim is
    # tested rather than asserted.
    cases = []
    for ci in (0, -6, -12):
        cases.append((f"cw x2 (1750,1000) C/I{ci:+d}",
                      [{"type": "cw", "frequency_hz": 1750, "ci_db": ci},
                       {"type": "cw", "frequency_hz": 1000, "ci_db": ci}]))
    for ci in (0, -6):
        cases.append((f"cw x3 (750,1750,2500) C/I{ci:+d}",
                      [{"type": "cw", "frequency_hz": 750, "ci_db": ci},
                       {"type": "cw", "frequency_hz": 1750, "ci_db": ci},
                       {"type": "cw", "frequency_hz": 2500, "ci_db": ci}]))
    return cases


def cw_awgn_cases() -> list[tuple[str, list[dict]]]:
    # The realistic case: a carrier on a tone AND a noisy channel. Excision has to
    # survive a floor that is no longer negligible beside the interferer.
    return [(f"cw 1750Hz C/I+0 + awgn {snr:+d}dB",
             [{"type": "awgn", "snr_db": float(snr)},
              {"type": "cw", "frequency_hz": 1750, "ci_db": 0}])
            for snr in (12, 3, 0, -3, -6)]


def impulse_cases() -> list[tuple[str, list[dict]]]:
    # Impulses are wideband, so they raise all eight bins at once and the tone
    # COMPARISON survives what would flatten an amplitude detector. Levels here run
    # to +40 dB over the signal at 100 strikes a second - past anything an HF
    # receiver with working AGC would pass - to find where that stops being true.
    return [(f"impulse {rate:g}/s peak+{peak}",
             [{"type": "impulse", "peak_db": peak, "decay_ms": 2.0, "rate_per_sec": rate}])
            for peak, rate in ((12, 5.0), (24, 5.0), (24, 50.0), (40, 20.0), (40, 100.0))]


def fade_cases() -> list[tuple[str, list[dict]]]:
    # TWO things had to be fixed before this family said anything at all.
    #
    # A fade shorter than a word cannot remove one: the three copies of the frame
    # are interleaved across all 392 ms, so 250 ms of blackout still leaves every
    # bit represented. Durations therefore start at 400 ms, around Trw.
    #
    # And a fade with no noise under it is not an impairment for THIS receiver at
    # any depth. Every decision it makes is a ratio between the eight bins, and a
    # flat fade scales all eight together - measured, 60 dB for 800 ms cost exactly
    # zero words. A fade only matters once there is a floor to fall toward, so each
    # case carries AWGN and the fade is what pushes the signal under it.
    return [(f"fade {depth}dB/{duration}ms + awgn +6",
             [{"type": "fade", "depth_db": depth, "duration_ms": duration,
               "first_seconds": 0.6, "period_seconds": 1.2, "shape": "raised_cosine"},
              {"type": "awgn", "snr_db": 6.0}])
            for depth, duration in ((24, 400), (40, 400), (40, 800), (60, 800))]


def slip_cases() -> list[tuple[str, list[dict]]]:
    # Sample slip is a transport defect, not a channel one: a dropped or duplicated
    # sample shifts every symbol boundary after it. The receiver acquires symbol
    # timing once and holds it (A.5.1.4 allows that at 10 ppm), so a slip is the one
    # perturbation that acquisition cannot absorb - it must be ridden out by the
    # word tracking instead. `sample_slip` must be the LAST impairment: it shifts
    # the timeline, so nothing downstream of it would stay aligned.
    # Cumulative drift is what matters, not the event count: the receiver's timing
    # is fixed at acquisition, so N events of L samples walk the symbol boundary by
    # N*L out of the 384 samples in a symbol. The sweep is written in those terms -
    # 16 single-sample slips move the boundary 4 %, which is nothing, while 16 x 24
    # walks it a FULL symbol and must break something.
    cases = []
    for kind in ("delete", "duplicate"):
        for count, length in ((16, 1), (16, 6), (16, 12), (16, 24)):
            drift = (count * length * 100) // SAMPLES_PER_SYMBOL
            cases.append((f"slip {kind} {count}x{length} ({drift}% sym)",
                          [{"type": "awgn", "snr_db": 12.0},
                           {"type": "sample_slip", "kind": kind, "length_samples": length,
                            "placement": "spaced", "first_seconds": 0.5,
                            "period_seconds": 0.15, "count": count}]))
    return cases


# The families in their sweep order; `--family all` runs every one.
CASE_FAMILIES = {
    "cw": cw_cases,
    "cw-offset": cw_offset_cases,
    "cw-multi": cw_multi_cases,
    "cw-awgn": cw_awgn_cases,
    "impulse": impulse_cases,
    "fade": fade_cases,
    "slip": slip_cases,
}


def build_cases(arguments) -> list[tuple[str, list[dict]]]:
    """(label, impairment list) for each point in the sweep."""
    cases: list[tuple[str, list[dict]]] = []
    for name, build in CASE_FAMILIES.items():
        if arguments.family in (name, "all"):
            cases.extend(build())
    return cases


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--core-tools", default=os.path.join(ROOT, "build", "bin"),
                        help="directory with modem_ale_2g_rx (build/bin)")
    parser.add_argument("--ale-tools", default=os.path.join(ROOT, "build", "bin"),
                        help="directory with offline modem_ale_2g_tx_live (build/bin)")
    parser.add_argument("--generator", default=os.path.join(ROOT, "external", "waveform-generator"),
                        help="public waveform-generator source checkout (read-only)")
    parser.add_argument("--work", default=os.path.join(ROOT, "build", "ale-impairment"))
    parser.add_argument("--family", default="cw", choices=[*CASE_FAMILIES, "all"])
    parser.add_argument("--engines", default="hard,soft")
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--words", type=int, default=8)
    parser.add_argument("--address", default="KG7")
    parser.add_argument("--seed-base", type=int, default=60000)
    parser.add_argument("--source-gain-db", type=float, default=-12.0)
    parser.add_argument("--toolchain-bin", default=os.environ.get("CAMPAIGN_EXTRA_PATH", WINLIBS_DEFAULT))
    return parser


def make_scenario(arguments, label: str, impairments: list[dict], source: str, trial: int) -> dict:
    return {
        "schema": "signal-lab.scenario/1",
        "test_id": "ale_2g_%s_%d" % (re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_"), trial),
        "seed": arguments.seed_base + trial,
        "source": {"path": source},
        "source_gain_db": arguments.source_gain_db,
        "reference": "auto",
        "clip_policy": "saturate",
        "description": "2G ALE %s" % label,
        "impairments": impairments,
    }


def run_point(arguments, env: dict[str, str], rx: str, renderer: str, files: dict[str, str], words: list[int],
              label: str, impairments: list[dict], engine: str) -> tuple[int, int, int] | None:
    """(transmitted, recovered, spurious) over the trials of one case; None when the renderer fails."""
    transmitted = recovered = spurious = 0
    for trial in range(arguments.trials):
        scenario = make_scenario(arguments, label, impairments, files["source"], trial)
        with open(files["scenario"], "w", encoding="utf-8") as handle:
            json.dump(scenario, handle, indent=2)

        code, output = run([sys.executable, "-B", renderer, "--scenario", files["scenario"],
                            "--output", files["impaired"], "--overwrite"], env)
        if code != 0:
            print("render failed for %s:\n%s" % (label, output), file=sys.stderr)
            return None

        wav_to_raw(files["impaired"], files["raw"], FS)
        code, output = run([rx, files["raw"], str(FS), "3", engine], env)
        decoded = [int(m, 16) for m in re.findall(r"word=0x([0-9A-Fa-f]+)", output)]

        transmitted += len(words)
        remaining = list(words)
        for value in decoded:
            if value in remaining:
                remaining.remove(value)
                recovered += 1
            else:
                spurious += 1
    return transmitted, recovered, spurious


def main() -> int:
    arguments = build_parser().parse_args()

    env = dict(os.environ)
    if arguments.toolchain_bin and os.path.isdir(arguments.toolchain_bin):
        env["PATH"] = arguments.toolchain_bin + os.pathsep + env.get("PATH", "")

    os.makedirs(arguments.work, exist_ok=True)
    tx = os.path.join(arguments.ale_tools, exe_name("modem_ale_2g_tx_live"))
    rx = os.path.join(arguments.core_tools, exe_name("modem_ale_2g_rx"))
    renderer = os.path.join(arguments.generator, "host", "render_scenario.py")
    for tool in (tx, rx, renderer):
        if not os.path.isfile(tool):
            print("missing: %s" % tool, file=sys.stderr)
            return 2

    # The stimulus words and tribits come from the real C++ transmitter (--dump plays no audio).
    code, output = run([tx, "sound", arguments.address, str(arguments.words), "0", "--dump"], env)
    if code != 0:
        print("frame dump failed:\n" + output, file=sys.stderr)
        return 1
    words = [int(w, 16) for w in re.search(r"^words:(.*)$", output, re.M).group(1).split()]
    symbols = [int(s) for s in re.search(r"^symbols:(.*)$", output, re.M).group(1).split()]

    files = {
        "source": os.path.abspath(os.path.join(arguments.work, "ale-source-48k.wav")),
        "impaired": os.path.abspath(os.path.join(arguments.work, "impaired.wav")),
        "raw": os.path.abspath(os.path.join(arguments.work, "impaired.raw")),
        "scenario": os.path.abspath(os.path.join(arguments.work, "scenario.json")),
    }
    write_wav(files["source"], render_48k(symbols, 0.5, guard_symbols=8))

    print("# 2G ALE under signal-lab impairments - %d words (%s), %d trials/point"
          % (len(words), arguments.address, arguments.trials))
    print("# %-28s %-6s %10s %10s %10s" % ("case", "engine", "recovery", "wer", "spurious"))

    for label, impairments in build_cases(arguments):
        for engine in [e.strip() for e in arguments.engines.split(",") if e.strip()]:
            counts = run_point(arguments, env, rx, renderer, files, words, label, impairments, engine)
            if counts is None:
                return 1
            transmitted, recovered, spurious = counts
            rate = (recovered / transmitted) if transmitted else 0.0
            print("  %-28s %-6s %10.4f %10.4f %10d" % (label, engine, rate, 1.0 - rate, spurious))
            sys.stdout.flush()

    return 0


if __name__ == "__main__":
    sys.exit(main())
