#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Prepare the small public fixture archives locally. This command never uploads."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import struct
import zipfile

IMAGE_A_SHA = "7bbbefe6fc44bd89d172bb6ebc795c951cc7cd0eb2596d24ee9188c8bc260866"
ION2G_SHA = "427f1c643253e55d02da38a84b26ad8e35ed95f2253f8a3844960fae6d8e9605"
ION2G_WAV_SHA = "0074c233fe0f53ce6f865efd384a0fa585032aabced5195e732df1bf919f4eaa"
COPYING = Path(__file__).with_name("COPYING")


def image_a_pcm():
    """Generate the PCM24 bytes; the enclosing file is verified before use."""
    import numpy as np
    # PCG64 is explicit rather than depending on a future default_rng default.
    values = np.random.Generator(np.random.PCG64(20261002)).integers(
        -(1 << 23), 1 << 23, 2_880_000, dtype=np.int64)
    # Deliberate positive/negative full-scale markers at 0 and 30 seconds.
    for position in (0, 1_440_000):
        values[position], values[position + 1] = (1 << 23) - 1, -(1 << 23)
    packed = np.empty((len(values), 3), dtype=np.uint8)
    for byte in range(3):
        packed[:, byte] = (values >> (8 * byte)) & 255
    return packed.tobytes()


def image_a():
    """Return the exact retained 60-second PCM24 stimulus, with no recorded input."""
    data = image_a_pcm()
    header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16,
                         1, 1, 48_000, 144_000, 3, 24, b"data", len(data))
    result = header + data
    if hashlib.sha256(result).hexdigest() != IMAGE_A_SHA:
        raise ValueError("NumPy output differs from the retained Image A identity")
    return result


def pcm16_wav(raw):
    """Add the canonical mono 48 kHz PCM16 WAV header without changing samples."""
    if not raw or len(raw) % 2:
        raise ValueError("WAV needs nonempty complete PCM16 frames")
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(raw), b"WAVE", b"fmt ", 16,
                       1, 1, 48000, 96000, 2, 16, b"data", len(raw)) + raw


def ion2g_call(path):
    """Verify the retained independent call before preparing its lossless wrapper."""
    if path is None or not path.is_file() or path.is_symlink():
        raise ValueError("ion2g-call needs the exact regular retained raw input")
    if path.stat().st_size != 1824000:
        raise ValueError("ION2G input size differs")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ION2G_SHA:
        raise ValueError("ION2G input SHA-256 differs")
    wav = pcm16_wav(raw)
    if hashlib.sha256(wav).hexdigest() != ION2G_WAV_SHA:
        raise ValueError("ION2G WAV wrapper differs")
    return {"ion2g-call-48000-mono-le.raw": raw, "ion2g-call.wav": wav}


def licensed_readme(title, description):
    return ("# " + title + "\n\n" + description.strip() + "\n\n"
            "Copyright (C) 2026 Paul R. Decker (KG7HF).\n"
            "SPDX-License-Identifier: GPL-3.0-or-later\n"
            "These test inputs and their accompanying metadata are provided under the GNU General Public License, "
            "version 3 or (at your option) any later version. See COPYING. No warranty.\n")


def write_pack(package_id, data, readme, output):
    """Write a deterministic, uncompressed ZIP and its exact local release pin."""
    if output.exists():
        raise ValueError("output must be a new directory")
    output.mkdir(parents=True)
    members = dict(data)
    members["README.md"] = readme.encode("utf-8")
    members["COPYING"] = COPYING.read_bytes()
    members["INDEX.sha256"] = "".join(
        hashlib.sha256(value).hexdigest() + "  " + name + "\n"
        for name, value in sorted(members.items())).encode("ascii")
    archive = output / (package_id + ".zip")
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_STORED) as package:
        for name, value in sorted(members.items()):
            info = zipfile.ZipInfo(package_id + "/" + name, date_time=(2020, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            package.writestr(info, value)
    pin = {"repository": "kg7hf/modem-workspace", "tag": package_id, "asset": archive.name,
           "format": "zip", "published": False, "bytes": archive.stat().st_size,
           "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
           "license": "GPL-3.0-or-later",
           "files": {package_id + "/" + name: {"bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
                     for name, value in sorted(members.items())}}
    (output / "package.json").write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
    return pin


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("image-a", "ion2g-call", "continuous-notices"))
    parser.add_argument("--input", type=Path, help="exact retained raw file; required for ion2g-call")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.kind == "image-a":
        if args.input is not None:
            raise ValueError("Image A is generated; no input file is accepted")
        name = "image-a-v1"
        data = {"FSRAND.WAV": image_a()}
        description = """The exact historical Image A CUT stimulus: 2,880,000 mono PCM24 frames at 48 kHz.
It is reproducible from PCG64 seed 20261002, uniform signed 24-bit integers, with full-scale
positive/negative markers at samples 0/1 and 1440000/1440001. The matching recipe was
recovered by comparing all generated bytes with the retained stimulus; this does not
claim recovery of the original author's script. There is no recorded RF or speech input
in this reproducing recipe. Data CRC32 is 93B97321.

Regenerate with the public test system:
python tools/publishing/test_data/prepare.py image-a --output NEW_DIRECTORY

Requires Python and NumPy (verified 2.0.2 and 2.4.2); PCG64 is explicit and the full
file SHA-256 is checked before packaging. FSRAND.WAV SHA-256:
7bbbefe6fc44bd89d172bb6ebc795c951cc7cd0eb2596d24ee9188c8bc260866

Use FSRAND.WAV with waveform-generator's WFG_ENABLE_IMAGE_A_TESTS=ON and WFG_FSRAND_WAV.
All original historical CRCs and CUT assertions remain unchanged."""
    elif args.kind == "continuous-notices":
        if args.input is not None:
            raise ValueError("continuous notices use the checked-in manifests")
        root = Path(__file__).resolve().parents[3]
        catalog = json.loads(Path(__file__).with_name("catalog.json").read_text(encoding="utf-8"))
        selected = {key: value for key, value in catalog["packages"].items()
                    if key.startswith("continuous-") and value["format"] == "tar.gz"}
        if len(selected) != 6:
            raise ValueError("six retained continuous archive pins are required")
        data = {"archive-pins.json": (json.dumps(selected, indent=2) + "\n").encode("utf-8"),
                "retained-hour-v1.json": (root / "tests/continuous/retained-hour-v1.json").read_bytes()}
        name = "continuous-inputs-notices-v1"
        description = Path(__file__).with_name("continuous-README.md").read_text(encoding="utf-8")
    elif args.kind == "ion2g-call":
        name = "m141-ion2g-call-v1"
        data = ion2g_call(args.input)
        description = """Independent-transmitter 2G ALE regression input captured by Paul R. Decker
on 2026-09-11: licensed ION2G 0.9.8.8 transmitted through a VB-Audio virtual cable,
recorded with m110_rx_capture and trimmed to the active call plus margin. This is
owner-produced test audio, not an ION2G software distribution and not an off-air capture.
ION2G is credited as the independent waveform source; no vendor executable or source
is included. The original capture cannot be regenerated by this packaging script.

The unchanged raw input contains 912,000 mono little-endian PCM16 samples at 48 kHz,
19 seconds, 1,824,000 bytes. The WAV adds only the canonical 44-byte PCM header;
extracting its samples produces the exact raw bytes. Raw SHA-256:
427f1c643253e55d02da38a84b26ad8e35ed95f2253f8a3844960fae6d8e9605
WAV SHA-256:
0074c233fe0f53ce6f865efd384a0fa585032aabced5195e732df1bf919f4eaa

Ground truth is a call from KG7HF to ABC with capabilities request and LQA orderwire
words. A complete supported ALE streaming replay recovered 46 words: 42 TO ABC,
CMD vcq (0xDDB1F1), CMD 0xD87FFF, TIS KG7 and DATA HF@; the address chain is KG7HF.
All words had zero reported Golay corrections, vote disagreements and residuals.
One call and message were decoded, with no additional station identifiers. This is
clean-path interoperability coverage, not a fading/noise performance qualification.

Repackage the retained raw input with the public test-system source:
python tools/publishing/test_data/prepare.py ion2g-call --input ion2g-call-48000-mono-le.raw --output NEW_DIRECTORY

Install using catalogue ID m141-ion2g-call-v1. Point the terminal's documented
independent ALE replay input at the installed m141-ion2g-call-v1/ion2g-call.wav.
Retain these independent bytes rather than replacing them with our own transmitter."""
    print(json.dumps(write_pack(name, data, licensed_readme(name, description), args.output), indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        parser_message = "fixture preparation: " + str(error)
        raise SystemExit(parser_message)
