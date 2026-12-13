# Measure the PathSim used by an ALE campaign

Copyright (C) 2026 Paul R. Decker. SPDX-License-Identifier: GPL-3.0-or-later.

`qualify_pathsim.py` produces a current **two-path composition** report for one
executable. It replaces the missing historical report dependency with an explicit,
reproducible measurement. It does not reproduce the predecessor's historical
report, certify a Rayleigh distribution or Doppler spectrum, or establish MIL-STD
conformance. No modem algorithm, simulator algorithm, scoring rule or stored input
is changed by this tool.

## Build and run

Build the public waveform-generator `pathsim_ref` target following its channel-sim
instructions. Use the exact executable and runtime libraries that the campaign
will use. The public campaign README describes that build. No radio, audio device,
private checkout, personal runner or credential is needed.

The report consumer and its default tests use Python's standard library. Producing
measurements and running the additional numerical tests require Python 3.10 or
later and NumPy. Install it in your own environment, for example:

```text
python -m venv .venv
# Activate .venv for your shell, then:
python -m pip install numpy
python -B -m unittest discover -s tests -p test_pathsim_qualification.py -v
python -B tests/campaign/tools/ale/qualification_numerical_check.py -v
python -B tests/campaign/tools/ale/qualify_pathsim.py --pathsim <channel-build>/pathsim_ref --out build/pathsim-qualification/qualification-report.json
```

On Windows add `.exe` and put the matching compiler runtime DLL directory on PATH.
The qualifier inherits that environment. It never installs dependencies itself.
Missing NumPy fails with instructions; numerical tests are not silently skipped.
The default CTest suite includes the standard-library report tests. Run the explicit
numerical command above as well when checking the complete qualifier implementation.

Supply the report to either campaign:

```text
python -B tests/campaign/tools/ale/ale_2g_pathsim_campaign.py --pathsim <channel-build>/pathsim_ref --qualification build/pathsim-qualification/qualification-report.json --help
python -B tests/campaign/tools/ale/ale_2g_link_pathsim_campaign.py --pathsim <channel-build>/pathsim_ref --qualification build/pathsim-qualification/qualification-report.json --help
```

`--help` lists campaign arguments without running a measurement. For a run, remove
`--help` and supply the tool paths, trial/condition selection and output directory
from the campaign README. The command-only renderer uses `--dump` and never plays
audio. A changed executable requires a new report. `--skip-qualification` remains
an explicit exploratory path and cannot be described as qualified.

The output path must be new. A failed composition test writes its measured values
and exits 1; an unreadable/malformed trace or failed process exits 2. Successful
composition checks exit 0. Temporary WAV and trace files are removed after each
probe; the small JSON report remains. Each child process has a 180-second timeout.
Allow about 0.6 GiB of temporary disk space for the largest trace. Processing is
sequential, with fixed-size trace blocks rather than loading the full trace.

## What is measured

The fixed profile is recorded in every report. It cannot be shortened or seeded
repeatedly until it passes:

- 8 kHz mono PCM16, two 600-second probes, PathSim seed 4242.
- Two paths at 0 and 2 ms with 1 Hz spread; then 0 and 5 ms with 5 Hz spread.
- Input is NumPy `default_rng(1)` Gaussian noise, FFT-limited to 300–3000 Hz,
  normalized to peak 0.25, quantized by truncating `32767*x` to PCM16.
- Commanded SNR is 60 dB. Statistics exclude the first two seconds, leaving
  4,784,000 samples per probe. All real samples still undergo the PCM comparison.

The parser validates the `M110PTr1` header, seed, exact path parameters and sequential
2048-frame blocks. The final truth block contains padding beyond the original WAV;
those samples are read but do not enter statistics or audio comparison. Additional
blocks, short data and nonfinite values fail.

For each path, `p[n] = |h[n]|²`. The reported split is
`mean(p_i) / sum(mean(p_j))`; power CV is `std(p_i) / mean(p_i)`.
It is **power CV**, not envelope CV. Each measured split must remain within the
existing strict 0.02 distance of 0.5, and each power CV must exceed the existing
0.5 threshold. No tap is independently renormalized. A finite realization can
fail; the tool does not retry another seed or change the duration.

These definitions describe a new current measurement, not a recovered formula for
the old report. Passing CV shows appreciable power variation; it does not prove a
Rayleigh distribution. Unit tests include static and unequal-power counterexamples.

## What the trace proves—and what it does not

The tool checks each captured product against `input * tap`, and reconstructs the
output from the real sum of path products times the block gain plus captured
noise. The arithmetic comparison allows 1e-10 absolute error. It then checks the
actual WAV against PathSim's documented `clamp[-1,1]`, multiply by 32767 and truncate
conversion, allowing two PCM16 counts. This catches a trace that describes one
composition while the saved WAV contains another.

This is a consistency check against actual output, not an independent proof that
the simulator's model is correct. Counts and fractions of saturated samples are
reported, never silently discarded. Tap balance and CV are pre-PCM channel
statistics. A pass does not mean the output is unclipped or guarantee waveform
fidelity. The focused numerical tests exercise trace/WAV mismatch, truncation,
final-block padding and the actual saturation rule.

## SNR stays a separate measurement

A separate 60-second, 1500 Hz, peak-0.25 tone probe commands 7 dB using the same
seed. After trimming two seconds, the tool measures the pre-PCM clean signal from
`y - noise` and the captured noise's one-sided Hann PSD in 58 nonoverlapping
one-second windows. Noise power sums the 3000 one-Hz bins from 300 through 3299 Hz.
The report records delivered SNR in that band, delivery offset, and the residual
under the retained campaign offset (default `-0.40` dB).

SNR is informational: no new acceptance tolerance or automatic correction is
introduced. A different campaign `--snr-offset` requires a report generated with
that same explicit option, so a stale residual is never labeled current. This
single direct-tone observation does not calibrate every level or fading geometry.
Its signal/noise decomposition is pre-PCM; clipping counts are recorded separately
and a clipped probe must not be interpreted as post-clipping audio quality.

## Report identity and reuse

The JSON contains schema/profile, executable name and SHA-256, producer script
SHA-256, Python/NumPy/platform versions, both measured cases and the informational
SNR probe. Consumers validate profile, complete finite values, both case verdicts,
trace error bounds, sample counts, executable hash and matching command offset.
They reject old unbound reports instead of printing that a revision is verified.
Runtime shared-library versions are not inferred from the executable hash: use the
same controlled runtime environment for qualification and campaigns, and regenerate
when it changes. A saved report is a local reproducibility record, not a signature
or proof that a third party did not edit its numbers.
