# Modem workspace

Copyright (C) 2026 Paul R. Decker. This package is licensed under GPL version 3 or
later; see [COPYING](COPYING). The waveform-generator dependency retains its own
GPL version 3 notices. No personal runner, credentials, radio or board is needed
for the offline tests below.

This workspace brings together the public 2G ALE and MIL-STD-188-110A/B
serial-tone projects. Use modem-terminal for the operator interface, modem-firmware
for an embedded station, or the libraries and offline tools directly.

## Projects and starting points

| Project | Purpose | Start here |
|---|---|---|
| [modem-core](https://github.com/kg7hf/modem-core) | Shared modem algorithms and protocol tools | [Contributor guide](https://github.com/kg7hf/modem-core/blob/main/CONTRIBUTING.md) |
| [modem-terminal](https://github.com/kg7hf/modem-terminal) | 2G ALE desktop UI for a local station or an embedded modem | [Build and test](https://github.com/kg7hf/modem-terminal/blob/main/docs/build-and-test.md) |
| [modem-firmware](https://github.com/kg7hf/modem-firmware) | Embedded 2G ALE station firmware | [Dependencies, builds and host tests](https://github.com/kg7hf/modem-firmware/blob/main/docs/public/build-and-test.md) |
| [radio-control](https://github.com/kg7hf/radio-control) | Shared radio-control drivers | [Build and install](https://github.com/kg7hf/radio-control/blob/main/README.md) |
| [os-frameworks](https://github.com/kg7hf/os-frameworks) | Embedded C++ task and messaging framework | [Build and test](https://github.com/kg7hf/os-frameworks/blob/main/docs/public-build.md) |
| [waveform-generator](https://github.com/kg7hf/waveform-generator) | Waveform generation, channel simulation and receiver tools | [Project guide](https://github.com/kg7hf/waveform-generator/blob/main/README.md) |
| [modem-workspace](https://github.com/kg7hf/modem-workspace) | Offline campaigns, scoring and test-data installation | Build and run below |

The [release source guide](docs/testing/release-sources.md) pins a compatible
source set and links each project's manual test instructions. Use those revisions
when reproducing the release checks. Large WAV and binary inputs are separate
[downloadable test packages](docs/testing/public-fixture-packages.md); the installer
verifies their hashes and also accepts local archives. Generated smoke tests do
not require those downloads.

## Learn how the system works

The [explainer index](docs/explainers/README.md) is the unified starting point
for the station, 2G ALE and M110 algorithms, radio drivers, embedded framework,
waveform tools and test system. Start with
[one ALE screen, two station locations](docs/explainers/shared-ale-station.md)
for the command, state and event paths shared by local and embedded operation. Then follow
[the audio path](docs/explainers/audio-path.md) for sample flow, buffering,
transmit sequencing and recovery.

## What this repository contains

This package provides the existing serial-tone M110 campaign runners, scorers,
receiver helper tests and 2G ALE command-line benches. The modem algorithms come
from an installed public ModemCore package. The public waveform-generator supplies
the maintained M110 transmitter/application receiver and channel/render tools.
There is no separate copy of the modem algorithms here.

For compatible public dependency revisions and the manual test entry points,
see [the release source guide](docs/testing/release-sources.md).

## Build and run

Use Python 3.10 or later, CMake 3.25 or later, a C++23 compiler and Git on PATH.
Git is used by the repository-output protection tests; they need no GitHub account
or credentials. Build/install
public modem-core with `M110_BODY_RECEIVER_CIR_ENGINE=ON`,
`M110_CW_TONE_CANCELLER=ON` and `M110_RECEIVE_BAND_LIMIT=ON`. Follow that project's
installation guide. Initialize waveform-generator's documented public submodules.
Use a matching compiler and C++ runtime for the installed core and these tools.

Build waveform-generator's standalone channel simulator first. These commands
use placeholder paths supplied by you, on Windows PowerShell or a Unix shell:

```text
cmake -S <waveform-generator>/channel-sim -B <channel-build> -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TOOLCHAIN_FILE=<your-host-toolchain.cmake>
cmake --build <channel-build> --target pathsim_chain pathsim_ref --parallel 2
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=<installed-core> -DWAVEFORM_GENERATOR_SOURCE=<waveform-generator> -DPATHSIM_CHAIN=<channel-build>/pathsim_chain
cmake --build build --parallel 2
ctest --test-dir build --output-on-failure -j 1
```

On Windows add `.exe` to executable paths and use the matching compiler's runtime
DLLs on PATH. A caller-supplied toolchain overrides the channel simulator's Windows
preset; no path to the author's computer is required. Python is mandatory: the
build does not silently omit the integration tests when it is absent.

The build places tools in `build/bin`. It builds the M110 tools directly from
waveform-generator's maintained `host/tools` sources, rather than expecting private
core test sources. The CTest suite includes capture edits, whole-burst delivery,
channel fit, two-pass anchor, burst-train release, re-encoding, level invariance,
real channel delivery, offline Python harness tests, and real ALE hard/soft frame
recovery. The ALE smoke also checks handshake frame dumps and proves attempted
audio output fails. `modem_ale_2g_tx_live` retains its historical CLI name, but this
package always links the unavailable audio backend, including on Windows.

## Run an M110 campaign

Copy the built `pathsim_chain` beside the tools in `build/bin` (and required runtime
DLLs on Windows). Set `CAMPAIGN_BIN` to that directory, using `$env:CAMPAIGN_BIN=...`
in PowerShell or `export CAMPAIGN_BIN=...` in a Unix shell. Set
`CAMPAIGN_EXTRA_PATH` only if child tools need an additional runtime directory.

```text
python -B tests/campaign/run_offline.py --spec tests/campaign/specs/smoke-offline-linux.json --out <new-run-directory> --jobs 2
python -B tests/campaign/run_offline.py --spec tests/campaign/specs/table101-300L.json --out <another-new-directory> --jobs 2 --list
```

The `-linux` spec name describes its historical origin; its current `pathsim_chain`
CLI works on both Windows and Linux. `--list` validates and lists work without
running a modem. Use `--cell ID` to select a governed cell, or `--shard I/N` to
partition a campaign. `merge_shards.py` refuses incomplete/mismatched result sets.
`rollup.py` compares summaries. Run each tool with `--help` for its arguments.

Each campaign writes `summary.json`, `summary.md`, individual decoder records and
logs. The scorer uses the **first delivered copy**, not a later or longer candidate.
It records missing/extra bytes, bit errors, acquisition, EOM and exact delivery.
Exit 2 means an infrastructure error; exit 1 means an enforced gate failed. A
record-only campaign can exit 0 while recording decoder misses. Read its
`gates_mode`, verdicts and counts before calling the result a pass.

Historical trust references retain their numerical records and tool hashes. They
are optional comparisons, not prerequisites for building. `trust_gate.py` checks
render/toolchain parity and reports decoder drift separately: a successful trust
command does not prove BER or exact-delivery gates passed. Rebuilding current
source on a different compiler does not establish historical bit parity.
The older `snapshot` specs require their original instrument executables; use the
`pathsim_chain` specs for the reproducible current-source route.

## Run 2G ALE offline

`build/bin/modem_ale_2g_bench --help` and
`build/bin/modem_ale_2g_link_bench --help` describe the word/link AWGN sweeps.
`modem_ale_2g_explain check` re-derives the worked protocol examples.
`modem_ale_2g_rx` reads raw mono signed 16-bit little-endian samples; its usage
lists batch/stream options. These are maintained core tools linked to public M141.

For the existing impairment campaign, build waveform-generator's host renderer
as its guide describes, then pass its source directory explicitly:

```text
python -B tests/campaign/tools/ale/ale_2g_impairment_campaign.py --core-tools build/bin --ale-tools build/bin --generator <waveform-generator> --work <new-ale-directory> --family cw --trials 1
```

The pathsim word/link campaigns also remain available. Their report records binary
hashes; `core_commit` is null because an installed package does not establish a
source checkout revision. Record the package version used alongside the report. They require explicit
`--pathsim <channel-build>/pathsim_ref` and `--qualification <your-report.json>`.
Read the instrument warnings in `ale_2g_pathsim_campaign.py`: a rebuilt reference
must be characterized for SNR/fading before a conformance claim. An explicit
`--skip-qualification` is exploratory only. These campaigns are measurements of
this implementation, not an independent certification.

## Install and verify test packages

The [fixture package guide](docs/testing/public-fixture-packages.md) lists the
exact packages, their intended consumers and local-archive commands. The included
installer and content checker use Python standard-library modules; NumPy is only
needed for optional Image A regeneration. The retained packages are published
and listed in the catalogue. Missing inputs or a hash mismatch are errors; the
installer does not silently substitute another recording.

```text
python -B tools/publishing/test_data/manage.py --package first-path-v1 --output inputs/article
python -B tools/publishing/check_public_content.py <source-tree>
```

CTest includes the installer, anonymous download and content-checker regression
tests. They use temporary synthetic fixtures and mocked transport, not a network
download or a large waveform generation. The installed input tree stays separate
from decoder results. Keep the continuous-input notices companion with all six
retained dwell packages.

## Retained inputs and scope

Generated smoke inputs need no download. Gap/file/prepared-comparison runners
accept explicit input directories and verify the recorded hashes. Their retained
fixtures are distributed separately as public test packages; source availability
alone does not establish that every historical capture can be replayed. Missing
inputs are errors, never successful skips. `run_prepared_comparison.py` and
`board/analyze_recording.py` only analyze supplied files; they do not operate a
board. Tests generate small synthetic records for those paths.

This release preserves the already-public M110 serial-tone family and adds 2G ALE.
It does **not** include private Appendix C/Appendix D modem implementations, WALE,
terminal/firmware UI tests, physical-board flashing or personal CI infrastructure.
The generic spec validator retains its established family validation rules; that
does not supply an unreleased waveform implementation.

Two private-family fixture tests are explicitly excluded from the public harness:
`SpecTests.test_appendix_c_specs_carry_table_c17` and
`SpecTests.test_appendix_d_spec_carries_table_10_4`. All other selected harness
assertions are retained. Private `test_campaign_offline`/`test_campaign_tools_ci`
exercise private checkout/runner orchestration, and `test_campaign_board_*` plus
`test_campaign_file_digest` exercise board-control helpers, so those files stay
private. The generic replay parser/fake-host tests remain useful offline tests;
real `run_replay.py` use requires a compatible separately supplied terminal
consumer. Its historical spec is not a claim that terminal is part of this package.

Desktop UI and plugin tests live in [modem-terminal](https://github.com/kg7hf/modem-terminal).
Embedded station host tests and board build procedures live in
[modem-firmware](https://github.com/kg7hf/modem-firmware). Follow their linked guides
above. Physical board and radio checks require the documented hardware; they are
separate from this repository's offline campaigns.

## Replay the retained one-hour inputs

The six retained modes have eleven applicable mode/engine combinations: adaptive
and SISO for 150L through 2400L, adaptive only for 75L. These are accelerated
**offline** decodes of a full hour of samples, not live one-hour endurance tests.
Install the selected public fixture package first, then run one case at a time:

```text
python -B tools/ci/run_continuous.py --decoder build/bin/m110_app_decode --inputs <installed-dwell-600L-directory> --case 600L:adaptive --out <new-result-directory>
python -B tools/ci/dwell_yardstick.py compare --report <new-result-directory>/combined.json --yardstick tests/continuous/dwell-yardstick.json --out <comparison-directory> --red-unless-ok
```

Execution requires Linux with readable cgroup-v2 memory counters at
`/sys/fs/cgroup` and `/proc/meminfo`. Windows users can use a Linux container or a
properly configured WSL environment; native Windows hour execution is not claimed.
The original admission policy estimates available memory before launch. It is not
a reservation or a new per-process memory cap. Missing counters or insufficient
headroom refuse the run. The decoder's peak RSS comes from Linux `wait4`, not a
sampled approximation. Timeout handling terminates the decoder process group.

The CLI verifies the complete capture/payload hashes and PN11 content, uses the
existing command flags and scorer, and retains the decoder log and result. It
never shortens an hour or substitutes generated audio for a retained recording.
Input verification occurs before launching anything. Output and installed-input
directories must be separate trees, so recording results cannot invalidate a package. `--timeout` defaults to the
existing 21,000-second bound. The installed decoder is identified by its file hash;
an unknown installed core source revision stays unknown.

The yardstick is an optional historical comparison, not a promise that a current
compiler reproduces that run. BER/stream/lock thresholds are unchanged. A failed,
missing or partial measurement cannot become a passing comparison. The public
adapter has no GitHub status-publishing path; `--post` is refused.

Continuous tests retain input, scoring, timeout and memory-admission assertions.
The two tests that require the private fleet registry are explicitly excluded.
Three yardstick tests for private GitHub posting/nightly workflow layout are also
excluded; offline comparisons, CLI exit rules and complete-selection checks remain.

The former independent off-air ALE recording and its batch/stream regression
checks have been withdrawn because the decoded payload contains a restricted
station identity. They are no longer public test inputs or part of this suite.
An old explicit `ALE_OFFAIR_DATA` configuration fails instead of silently skipping
that coverage. Generated ALE tests remain; the separately published independent
ION2G virtual-cable replay remains available for its documented terminal tests.
Neither is a replacement for the withdrawn off-air regression.

The [PathSim composition guide](docs/testing/pathsim-composition.md) provides the
current report producer, its explicit NumPy setup and numerical tests. Run it on
the exact `pathsim_ref` executable before the ALE fading campaigns. Both campaign
consumers require the current binary-bound report unless explicitly exploratory.
The retained historical report is still unavailable; current measurements do not
reconstruct its provenance or establish historical calibration. This check covers
two-path composition, not a Rayleigh-distribution, Doppler or standards certificate.
The existing SNR correction stays unchanged and the report labels its direct-tone
SNR result as informational. Generated-input unit/integration tests and direct
AWGN benches do not require a qualification report.
