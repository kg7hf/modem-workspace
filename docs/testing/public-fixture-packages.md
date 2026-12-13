# Public fixture packages

Copyright (C) 2026 Paul R. Decker. SPDX-License-Identifier: GPL-3.0-or-later.

The fixture catalogue keeps the exact inputs separate from the test executables.
You can prepare or supply the packages on your own PC; no personal runner, radio,
private repository token or network share is required. The installer checks both
the archive and each extracted file. It never executes downloaded code.

All 11 catalogue packages are public. The first-path package remains unchanged;
the other 10 packages are now available from the public core and
[workspace releases](https://github.com/kg7hf/modem-workspace/releases).
Anonymous downloads have been checked against every archive and member hash.
No account or token is needed. The six continuous inputs total about 2 GB;
install the modes your selected campaign needs, plus their licensing companion.

## Package inventory

| Catalogue ID | Input and consumer | Availability |
|---|---|---|
| `first-path-v1` | Six synthetic M110 article cases, 12 WAVs with the original metadata; core article tests. | Existing public `modem-core` release, unchanged. |
| `cw-reference-v1` | Synthetic CW cancellation vectors and reports; core M110 tests. | Public `modem-core` release; public regeneration scripts ship with that core package. |
| `image-a-v1` | Exact 60-second mono PCM24 `FSRAND.WAV`; waveform-generator Image A CUT checks. | Public generated test-data release. |
| `m141-ion2g-call-v1` | Independent ION2G virtual-cable call, exact raw PCM plus lossless WAV; terminal ST03 receive checks. | Public licensed test-data release; not an off-air recording or vendor software distribution. |
| `continuous-{2400,1200,600,300,150,75}l` | Complete retained one-hour M110 PN11 inputs, six separate archives. | All six exact archives are public, unchanged and anonymously verified. |
| `continuous-inputs-notices-v1` | GPL text, redistribution notice, exact continuous input and archive manifests. | Public companion; distribute alongside the six dwell archives. |

[`catalog.json`](../../tools/publishing/test_data/catalog.json) records exact byte
counts, SHA-256 values and member names. Package identity and numerical test
expectations are independent: do not change expected results to accept changed
input bytes. The small package preparer emits a separate `package.json`; compare
it with the reviewed catalogue before scheduling a new release.

## Download and install inputs

Use Python 3.10 or later for the full public test system. The installer itself
uses only Python's standard library. NumPy is needed only to regenerate Image A.
Run from the public test-system source root:

```text
python tools/publishing/test_data/manage.py --package first-path-v1 --output inputs/article
python tools/publishing/test_data/manage.py --package m141-ion2g-call-v1 --output inputs/ale-replay
python tools/publishing/test_data/manage.py --package image-a-v1 --output inputs/image-a
python tools/publishing/test_data/manage.py --package cw-reference-v1 --output inputs/cw
python tools/publishing/test_data/manage.py --package continuous-300l --output inputs/300L
python tools/publishing/test_data/manage.py --package continuous-inputs-notices-v1 --output inputs/notices
```

For an already downloaded file, add `--archive /your/files/PACKAGE.zip` using
your own Windows or Unix path. `--archive` bypasses the
network, but not validation. Without it, a published entry downloads anonymously
through GitHub's release API into `--cache` (default `test-data-cache`). Environment
tokens are not sent. A missing asset, corrupt archive or failed download is an
error, not a successful skipped test. Prepared entries refuse network access even
when a private token happens to be present.

`--output` must be new or contain the exact installed inventory already. A changed
existing directory is rejected rather than overwritten. Extraction stages into a
new sibling directory and renames it only after successful checks. Links,
reparse points, traversal, duplicate names, unexpected files, case collisions and
nonportable member names are rejected. Pinned per-member sizes, a 2 GiB per-file
limit and an 8 GiB expanded-total limit bound these packages. Archive members are
streamed rather than loaded wholesale into memory. A failed extraction leaves no
partially accepted output directory. Keep the cache and output on a filesystem
you control; this tool does not defend against another process actively changing
those paths during installation.

Consumer paths after these commands:

- Terminal independent ALE replay: `inputs/ale-replay/m141-ion2g-call-v1/ion2g-call.wav`.
  Supply this exact file to the terminal's documented independent replay setting.
- Core article data: `inputs/article/first-path-v1`, or install into core's
  `test-data` directory for its documented `MODEM_ARTICLE_DATA=ON` option.
- Core CW data: `inputs/cw/cw-reference-v1`; follow core's `tests/data/cw` guide.
- Waveform-generator Image A: set `WFG_ENABLE_IMAGE_A_TESTS=ON` and
  `WFG_FSRAND_WAV` to `inputs/image-a/image-a-v1/FSRAND.WAV` when configuring.
- Continuous replay: each mode directory contains `capture.wav` and `payload.bin`.
  Keep modes separate and supply the corresponding directory to the public
  campaign recipe. Do not point one mode at another mode's input.

## Reproduce Image A without an input file

```text
python -m pip install numpy==2.4.2
python tools/publishing/test_data/prepare.py image-a --output /your/new/image-a-package
```

The recipe uses explicit PCG64 seed `20261002`, draws 2,880,000 signed 24-bit
integers, and writes mono 48 kHz PCM24. Four deliberate full-scale markers occupy
samples 0, 1, 1,440,000 and 1,440,001: positive then negative at 0 and 30 seconds.
They preserve the existing full-scale edit checks. The RIFF header and packing
are fixed. Both NumPy 2.0.2 and an independent 2.4.2 run reproduced every byte of
the retained 8,640,044-byte file, including data CRC32 `93B97321`.

This is an exact matching recipe recovered by comparison with the retained input;
it is not a claim that the original author's script was recovered. The recipe
contains no RF recording, speech or station-message input. It verifies the full
WAV SHA-256 before packaging, so a future numerical-library change cannot silently
replace the fixture. All original historical Image A CRCs and all five CUT
scenarios remain unchanged. The normal generated-input CUT checks also remain.

ZIP timestamps, member ordering, file modes and storage method are fixed. Repeating
preparation produces the same archive. The archive includes its own GPL text,
Paul's notice, recipe description and member hashes. Full regeneration is a
mandatory preparation check, separate from the standard-library-only installer
unit tests; those exercise changed-generator rejection without pretending that a
mock is a successful generation.

## Other recipes and retained inputs

The existing first-path archive's README describes its six channels and SNR
calibration. It still contains an old note that its renderer was private. The
public source now supplies the underlying tools: the campaign build's
`m110_tx_to_pcm` and `m110_wav_resample_ref`, and waveform-generator's channel-sim
`pathsim_ref`. The reference resampler is intentional: the archive used its
192-tap Blackman-windowed sinc rule. Do not substitute the fast resampler when
comparing historical bytes.

For example, after building those tools and putting them on PATH, reproduce the
`fp1-echo-group` recipe in a new working directory:

```text
python -c "from pathlib import Path; Path('payload.bin').write_bytes(bytes.fromhex('4869'))"
m110_tx_to_pcm --bits 24 300 long tx.pcm --file payload.bin
python -c "import wave; from pathlib import Path; w=wave.open('input.wav','wb'); w.setparams((1,3,48000,0,'NONE','not compressed')); w.writeframes(bytes(72000)+Path('tx.pcm').read_bytes()+bytes(72000)); w.close()"
m110_wav_resample_ref input.wav level-8k.wav 8000 -12
pathsim_ref --spread 5 --delay2 5 --spread2 5 --snr 6.26 --seed 3 level-8k.wav pathsim-8k.wav
m110_wav_resample_ref pathsim-8k.wav fp1-echo-group.wav 48000
```

Other cases give their rate, preamble, seed and channel commands in their own
JSON `generation.commands` fields. The payload is always the two bytes `48 69`
("Hi"). The historical seed-selection helper is not needed to reproduce the
already selected cases. These commands expose the recipe, not a new calibration
or a claim of bitwise parity: the retained archive used MinGW GCC 14.2 and
PathSim's C-runtime random sequence, which may differ on another platform.
Compare generated hashes with each case's stage hashes before claiming parity.
Keep the immutable archive and its original assertions for the article regression.

The CW package's core guide provides its deterministic transmitter, interferer
and cancellation recipe. Its 11 waveform, sample and report files have been
regenerated byte for byte. The package includes the public prototype source
hashes, GPL text and regeneration instructions.

The former independent off-air ALE recording has been withdrawn: its decoded
payload contains a restricted station identity. Its package, preparation route,
content approvals and public batch/stream regression are removed. Do not reuse
an older cached copy for public testing or distribution. There is no cleared
replacement for that off-air coverage. The independent ION2G virtual-cable call
below remains available; it is different coverage, not a replacement recording.

Prepare the licensing companion for the retained continuous inputs with:

```text
python tools/publishing/test_data/prepare.py continuous-notices --output /your/new/continuous-notices
```

The six continuous inputs are synthetic PN11, not recorded station traffic. The
retained recipe used seed 60000, SNR offset -0.40 dB and complete payloads of
`rate * 3600 / 8` bytes. Each archive and member hash, PN11 payload and WAV geometry
has been checked without decoding six hours again. The manifests retain original
tool hashes. Use retained bytes for exact regressions; rebuilding on another
compiler may change floating-point channel output. The public current-source
campaign recipes are the route for new experiments, with their own recorded
parameters and results. The licence companion accompanies the unchanged archives
so the old data is not repacked merely to add notices.

Ham callsigns are allowed. Release checks exclude the specifically prohibited
Army/Air Force identifiers from source and actual decoded/generated payloads.
A byte search alone does not clear a WAV, compressed archive or modulated signal.
The concise `tools/publishing/test_data/content-reviews.json` records bind the
known recipes/member reviews to their exact hashes. Run the checker on staged
source and archives with that file; do not include Python cache files in a source
export. The six retained archives contain 19 incidental identifier-shaped
sequences inside DEFLATE data. The narrow gzip-tar inspection checks their real
headers, names and members instead of treating compressed coincidences as station
text. Each opaque member still needs its own review, and real uncompressed
literal matches remain rejected.

```text
python tools/publishing/check_public_content.py /your/staged/fixtures --reviews tools/publishing/test_data/content-reviews.json
```

These packages use explicit generated payloads or the reviewed supported ALE
decode; they do not infer content clearance from a quiet byte search.

## Remaining consumer scope

The public terminal deliberately excludes legacy applications and their
`legacy/tests/system` v1/v2 batteries. Those private archives are not dependencies
of the maintained public terminal test graph. Its required independent ALE replay
is the `m141-ion2g-call-v1` package above. The terminal public build guide lists
its native/embedded operator, provider, station and wire tests separately from
hardware qualification. Optional user-supplied captures need their own source
and payload review before adding them to a public package.

For future packages, review their source, payloads and exact pins before adding
them to a release. Upload approved assets and licence companions, then verify
anonymous retrieval before changing `published` to true. The 11 packages in the
current catalogue have completed that process; local archives remain useful for
offline installation.

## Preserve the independent ALE replay

The `m141-ion2g-call-v1` package contains the owner's 19-second virtual-cable
capture from licensed ION2G 0.9.8.8, made on 2026-09-11. It is useful because a
separate transmitter produced it; substituting our transmitter would remove that
independent check. The capture is not off-air, contains no speech, and distributes
no ION2G program or source. The source README's historical installation path is
omitted from the public provenance without changing any PCM sample.

The raw SHA-256 is
`427f1c643253e55d02da38a84b26ad8e35ed95f2253f8a3844960fae6d8e9605`.
The canonical WAV adds 44 header bytes and has SHA-256
`0074c233fe0f53ce6f865efd384a0fa585032aabced5195e732df1bf919f4eaa`.
Complete supported ALE replay recovered the expected 46 words for KG7HF to ABC,
including capability and LQA orderwire words, with no additional station IDs.
This is a clean-path interoperability test, not a channel-performance claim.

To reproduce the package from the retained raw input, with no external software:

```text
python tools/publishing/test_data/prepare.py ion2g-call --input ion2g-call-48000-mono-le.raw --output NEW_DIRECTORY
```

The command checks exact size and SHA before writing the archive, checks the WAV
identity, and includes GPL, credit and usage notes. It cannot recreate the original
capture without that retained raw input. Download the pinned public package
anonymously using the installer above, or supply the verified archive explicitly
when working offline.
