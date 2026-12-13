<!--
Copyright (C) 2026 Paul R. Decker
SPDX-License-Identifier: GPL-3.0-or-later
-->

# Explainers and detailed documentation

This is the shared reading index for the public modem projects. Start with a
system walkthrough, follow the relevant algorithm or subsystem, then use its API
reference and tests when integrating or changing it. The explainers combine
high-level and plain-language descriptions with detailed implementation
walkthroughs, examples and source references.

Use the [release source guide](../testing/release-sources.md) for a compatible
build and its manual test commands. The links below follow the maintained
project documentation; the original Signal Path articles describe their own
historical source revisions.

## Start with the complete station

[One ALE screen, two station locations](shared-ale-station.md) follows Scan from
the operator controls through the local or embedded station and back to the UI.
It explains shared protocol behavior, host-specific integration, settings,
results, events, disconnect policy and PC-owned history/reporting.

[From radio audio to decoded message, and back to RF](audio-path.md) traces
receive samples, channel boundaries, transmit preparation and drain, recording,
monitoring and recovery. Its diagrams compare PC and embedded ownership and
show why queued audio is different from completed playback.

Then use the [terminal documentation index](https://github.com/kg7hf/modem-terminal/blob/main/docs/README.md)
for operator instructions, provider APIs, serial transport and the ALE1 wire
reference. The [firmware overview](https://github.com/kg7hf/modem-firmware/blob/main/README.md)
covers execution roles, startup, builds and board support;
[its station service](https://github.com/kg7hf/modem-firmware/blob/main/services/ale_station/README.md)
connects the wire operations to the embedded station.

## Architecture and design references

Use the block diagram in [the shared station walkthrough](shared-ale-station.md)
to locate a responsibility, then follow the owning design below. The Scan
sequence diagram shows how commands, results and observed state fit together.

| Area | Public design documents | What to look for |
|---|---|---|
| Terminal and station backends | [Station session architecture](https://github.com/kg7hf/modem-terminal/blob/main/docs/architecture/station.md) | Worker ownership, local/remote provider lifetimes, settings and checked shutdown. |
| Modem algorithms | [2G ALE architecture](https://github.com/kg7hf/modem-core/blob/main/docs/ale/README.md) and [M110A/B package design](https://github.com/kg7hf/modem-core/blob/main/docs/m110a/README.md) | Processing stages, streaming state, memory ownership and integration boundaries. |
| Embedded station and radio | [Firmware architecture and roles](https://github.com/kg7hf/modem-firmware/blob/main/README.md) and [radio selection design](https://github.com/kg7hf/modem-firmware/blob/main/docs/design/radio-selection.md) | Station/device ownership, board responsibilities and explicit radio binding. |
| Shared radio driver | [RadioControl integration](https://github.com/kg7hf/radio-control/blob/main/docs/public/integration.md) | Transport, clocks, operations, readiness and cleanup. |
| Embedded framework | [Framework architecture](https://github.com/kg7hf/os-frameworks/blob/main/docs/architecture/os.framework.architecture.md) and [hardware operations](https://github.com/kg7hf/os-frameworks/blob/main/docs/design/os.framework.hardware.md) | Task and driver boundaries, DMA, timers, completion and buffer ownership. |
| Waveform generation and channel models | [Documentation map and design references](https://github.com/kg7hf/waveform-generator/blob/main/docs/README.md) | Signal-chain modules, retained waveforms, Watterson channel design and validation methods. |

Some design documents also contain proposed extensions. Follow their status and
scope notes when distinguishing the current implementation from future work.

## 2G ALE algorithms

The [2G ALE reading guide](https://github.com/kg7hf/modem-core/blob/main/modem/m141/README.md)
orders the words/frames, coding/modulation, receiver and framing/link explainers.
Read the [architecture overview](https://github.com/kg7hf/modem-core/blob/main/docs/ale/README.md)
for module responsibilities and the
[usage reference](https://github.com/kg7hf/modem-core/blob/main/docs/ale/usage.md)
for calling sequences, buffer ownership and integration examples.

## M110A/B serial-tone modem

The [current package guide](https://github.com/kg7hf/modem-core/blob/main/docs/m110a/README.md)
links the complete transmit/receive integration, receiver orchestration and
hosted decoding/completion explainers. It also links the stage-level material
on modulation, scrambling, audio processing, acquisition and equalization.

The [Signal Path article and explainer index](https://github.com/kg7hf/modem-core/blob/main/docs/README.md)
is the teaching route through those stages. The
[receive API guide](https://github.com/kg7hf/modem-core/blob/main/docs/m110a/receive-api.md)
and [testing guide](https://github.com/kg7hf/modem-core/blob/main/docs/m110a/testing.md)
describe the current application contracts and runnable checks.

## Radio and embedded services

- [RadioControl integration](https://github.com/kg7hf/radio-control/blob/main/docs/public/integration.md):
  explicit radio selection, serial/clock ownership, operations and failure handling.
- [Firmware radio host](https://github.com/kg7hf/modem-firmware/blob/main/services/radio_host/README.md):
  the USB audio/control service and the interfaces supplied by a board port.
- [Embedded framework usage](https://github.com/kg7hf/os-frameworks/blob/main/docs/design/os.framework.usage.md):
  worked task, UART, flash, subscription, shared-buffer and shutdown sequences.
- [Framework architecture](https://github.com/kg7hf/os-frameworks/blob/main/docs/architecture/os.framework.architecture.md):
  ownership and execution boundaries. The usage guide links the detailed task,
  operation, notice and stream references and distinguishes implementation from proposals.

## Waveforms, channel simulation and test results

The [waveform-generator module index](https://github.com/kg7hf/waveform-generator/blob/main/docs/modules/README.md)
is the complete reading map for signal rendering, noise/interference, fading,
channel simulation, capture, replay, board playback and encoder integration.
Start with its [ALE and M110 host examples](https://github.com/kg7hf/waveform-generator/blob/main/docs/public-host-examples.md)
for a small offline experiment, then use
[corpus rendering and scoring](https://github.com/kg7hf/waveform-generator/blob/main/docs/modules/corpus-rendering-and-scoring.md)
to understand generated inputs and receiver results.

The [workspace guide](../../README.md) supplies campaign and scoring commands.
[Downloadable test inputs](../testing/public-fixture-packages.md) explains package
selection and verification. [PathSim composition measurements](../testing/pathsim-composition.md)
describes the simulator checks and their limits. A successful test run establishes
its stated checks; use the documented conditions when discussing conformance or
radio performance.

## Keep this index useful

Keep each detailed explainer with the project that owns its implementation.
Add new system walkthroughs here, and maintain the linked project indexes when
subsystem explainers change. Update usage examples with their APIs. State whether
a behavior is implemented, checked in software or measured on hardware, and keep
build instructions linked rather than copying commands into several articles.
