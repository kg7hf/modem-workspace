<!--
Copyright (C) 2026 Paul R. Decker
SPDX-License-Identifier: GPL-3.0-or-later
-->

# From radio audio to decoded message, and back to RF

[All explainers](README.md) | [The shared station](shared-ale-station.md) | [Build and test guides](../testing/release-sources.md)

## The 50,000-foot view

The station decides what to receive or transmit. Audio carries the samples that
make those decisions useful. The receive path must preserve their order and
identify missing intervals. The transmit path must keep their storage alive,
wait for radio readiness, and distinguish queued audio from completed playback.

A local station uses modem-terminal's Audio and Radio providers. An embedded
station uses its board's audio and radio services. Both use modem-core's ALE
algorithms. The ALE1 connection between the PC and the board carries commands,
state and decoded events; it carries no PCM audio.

This article follows the current public 2G ALE paths. The underlying ownership
and timing rules also matter to other modems, but this does not describe an
M110 terminal integration or a generic converter for every sound-card format.

## Plain-language explanation

A block of samples is a short piece of a continuous signal. The decoder needs
to know which piece it has, which channel it belongs to, and whether anything
was lost before it. Receiving a block late is different from losing samples.
Replacing a lost interval with adjacent samples would change the signal's timing.

On transmit, preparing the sound is only the beginning. The radio must be on
the intended channel and ready to transmit before playback starts. After the
last block is submitted, audio may still be queued. Unkeying at that point can
cut off the end of the message.

The Audio page's levels and the radio's status describe different parts of this
process. A moving meter proves neither a valid decode nor a successful RF
transmission.

## Receive: one source, several consumers

```mermaid
flowchart TB
    subgraph PC["Local station on the PC"]
        PR["Radio audio endpoint"] --> Capture["Native Audio capture"]
        Capture --> Fan["NativeAudioSession and AudioFanout"]
        Fan --> Route["ALE route: channel fence and RX gain"]
        Route --> Decode["ALE receive provider and modem-core"]
        Fan --> Record["RX recorder: source samples"]
        Fan --> Monitor["Monitor: separate gain and output"]
        Decode --> LocalEvent["Local station reception event"]
    end
    subgraph Embedded["Station on the board"]
        ER["Radio audio endpoint"] --> USB["Board USB audio host"]
        USB --> Service["Radio service"]
        Service --> Ring["Shared RX ring and segment markers"]
        Ring --> Modem["Modem role and modem-core"]
        Modem --> BoardEvent["Firmware station reception event"]
    end
    LocalEvent --> History["PC display, history and eligible HFLINK reports"]
    BoardEvent --> ALE1["ALE1 decoded event, no PCM"]
    ALE1 --> History
```

These are alternative deployments, with separate decoder instances. The arrows
show data flow, not one thread per box. The embedded ring represents the current
shared-memory board integration; processor roles and memory placement belong to
the board port, not to the PC wire protocol.

### The PC capture contract

[`AudioInput::capture()`](https://github.com/kg7hf/modem-terminal/blob/main/include/terminal/audio.hpp)
writes into a caller-owned byte span. Its result distinguishes a block, a gap,
a temporarily empty live queue and actual source completion. An empty live
queue is not EOF.

Each block carries a source/session/epoch identity, its exact format, the first
frame position and a frame count. A frame contains all configured channels.
For example, 480 frames of mono 16-bit PCM at 48 kHz occupy 960 bytes and span
10 ms. Stereo frames of the same duration occupy twice as many bytes. These are
format calculations, not a promised capture callback size or scheduling interval.

The generic Audio contract describes channel order, container bits, valid bits,
encoding and byte order. It does not imply resampling or downmixing. The current
local ALE receive route requires its supported 48 kHz mono PCM16 format. The ALE
provider converts that representation to the normalized floating-point samples
used by the decoder. Choosing some other format in a device dialog does not add
a conversion stage to the route.

[`NativeAudioSession`](https://github.com/kg7hf/modem-terminal/blob/main/shared/audio/native_audio_session.cpp)
reads the source through its serialized owner and publishes into
[`AudioFanout`](https://github.com/kg7hf/modem-terminal/blob/main/shared/audio/audio_fanout.cpp).
Each subscriber has a bounded queue containing copies. Publication does not call
the decoder or recorder inline, and a slow subscriber cannot make acquisition
wait for it. When its queue fills, that subscriber loses its oldest queued
blocks and receives a gap before the retained samples. Other subscribers keep
their own queues and loss accounting.

### Gain and retuning belong to the receiving context

[`LiveAleRoute`](https://github.com/kg7hf/modem-terminal/blob/main/shared/ale/live_audio_route.cpp)
applies the ALE RX software level to its private copy. It applies that level
once; a busy decoder submission retains the same adjusted block for a later
owner turn. The level passed with the block describes the gain already applied.
The raw RX recorder and the monitor do not receive this adjusted copy.

A retune changes what the radio is listening to even if the sound device keeps
running. The ALE route discards its pending tune/settle interval, waits for the
capture watermark, and also excludes the first completed block that could
straddle the boundary. It then admits the new channel context. Raw capture and
other subscribers continue; a recorder can retain the interval that the ALE
decoder deliberately excludes.

Source identity, channel generation and gain context serve different purposes.
Do not merge samples or carry measurements across a boundary merely because
the device name is unchanged. The receive implementation owns the corresponding
decoder reset and noise-baseline rules.

### The embedded receive path

The current board path carries 48 kHz signed 16-bit mono PCM through the
[radio service](https://github.com/kg7hf/modem-firmware/blob/main/services/radio_host/radio/radio_service.cpp)
and [shared receive ring](https://github.com/kg7hf/modem-firmware/blob/main/common/include/link/rx_shared.hpp)
to the [modem role](https://github.com/kg7hf/modem-firmware/blob/main/roles/modem/modem.cpp).
The producer and consumer own different indices. The board integration supplies
memory visibility and ordering; a C++ pointer copied into a message does not
establish either property.

The service skips forwarding while the modem renders a transmission or the radio
transmits. A USB receive hole, a skipped interval or a full shared ring causes
a new segment before subsequent samples are decoded. A known ring overflow can
be counted; a segment boundary alone does not measure every missing physical
sample. Decoded receptions return to the station, which provides the PC event.

This is a simplex integration. The diagram does not promise simultaneous decode
and transmit or an uninterrupted receiver during waveform rendering.

## Three different time descriptions

| Description | What it represents | What it must not be used to infer |
|---|---|---|
| Sample/frame position | Position within a particular source and continuity context | UTC reception time, or continuity across a restarted device |
| Monotonic time | Operation deadlines, progress age and elapsed time | Calendar time, or precise DAC output time from a host submission timestamp |
| UTC mapping | Time associated with a reception for logs and reports, when available | RF time inferred solely from when the PC received an event |

The source's next position is distinct from how many frames a subscriber received.
Gaps can advance the former without advancing the latter. Unknown loss remains
unknown. Recovery must not join a new source's first sample to an old stream as
if no interruption occurred.

The current Windows backend uses WinMM buffer completion and software accounting.
Those observations have practical limits: they are not a calibrated measurement
of the radio's ADC/DAC latency. The [ALE1 reference](https://github.com/kg7hf/modem-terminal/blob/main/docs/reference/ale1-wire.md)
owns embedded event timing and UTC validity; the radio's audio clock and the PC's
wall clock are not interchangeable.

## Transmit: render, prepare, play, drain, restore

A successful sounding follows the stages below. The station/transmit owner is
the local engine and its adapters on the PC, or the firmware station and radio
service on the board. The diagram combines those responsibilities to explain
ordering; it does not introduce a new cross-platform task or API.

```mermaid
sequenceDiagram
    participant Owner as Station and transmit owner
    participant Render as ALE renderer
    participant Radio as Radio control
    participant Audio as Audio output
    Owner->>Owner: Validate permission and channel context
    Owner->>Render: Render sounding into owned storage
    Render-->>Owner: Samples ready, storage retained
    Owner->>Radio: Prepare channel and request key
    Note over Radio: Check radio state and supported tuner/settling work
    Radio-->>Owner: Key preparation complete
    loop Regular service turns
        Owner->>Audio: Submit next samples when capacity permits
        Audio-->>Owner: Admission or progress
    end
    Note over Owner,Audio: Final submission is not playback completion
    Audio-->>Owner: Backend drain/completion condition
    Owner->>Radio: Unkey and restore receive arrangement
    Radio-->>Owner: Cleanup confirmed
    Owner->>Owner: Release operation storage and publish outcome
```

The local path renders into its supplied transmit storage before acquiring the
playback operation. Rendering failure therefore does not require keying the
radio. [`AleLinkPlayback`](https://github.com/kg7hf/modem-terminal/blob/main/shared/ale/link_playback.cpp)
and its [host environment](https://github.com/kg7hf/modem-terminal/blob/main/modules/station/ale_local/host_environment.hpp)
coordinate channel confirmation, receive exclusion, key preparation and playback.
The Audio provider owns audio device operations; it does not decide TX permission
or issue raw radio commands.

Preparation is model-specific. A tuner option, a split-scan arrangement and a
VFO swap can require driver operations and readback before audio starts. A
serial write or a guessed delay cannot replace the driver's checked result.
The [RadioControl guide](https://github.com/kg7hf/radio-control/blob/main/README.md)
and [integration reference](https://github.com/kg7hf/radio-control/blob/main/docs/public/integration.md)
describe the supported models and qualification limits. This sequence is not a
claim that every supported radio has completed every parked-transmit bench test.

### PC playback ownership

| Operation | What the caller may conclude |
|---|---|
| `begin_playback(token)` at the provider boundary | The matching configured stream admitted this playback identity. |
| `submit_playback(token, first_frame, samples)` | On success, the provider copied the submitted bytes. Busy consumes no samples. |
| `finish_playback(token, end_frame)` | No more payload will be submitted for that playback. It may still be queued. |
| `playback_progress(token)` | The provider's observed progress and terminal state for that token. |
| `abort_playback(token)` | Checked cancellation for the matching playback; radio cleanup is still a separate responsibility. |

Use the [Audio API reference](https://github.com/kg7hf/modem-terminal/blob/main/docs/reference/providers.md)
for the exact interfaces. The session wrapper returns a token from the selected
stream; the underlying provider receives that identity. Keep the same input block
and frame position after busy. Return to the normal owner loop so capture,
control and deadlines continue to be serviced.

The local host adapter retains the whole rendered span until playback closes,
even though each admitted output block is copied. The modem TX software gain
is applied before output admission. On retry it is computed from the original
caller bytes, so retrying does not repeatedly scale an already scaled block.

The [WinMM backend](https://github.com/kg7hf/modem-terminal/blob/main/modules/audio/native/winmm_audio_backend.cpp)
credits output buffers returned with `WHDR_DONE` during normal playback. Its stop
sequence prevents buffers returned by reset from being credited as played payload.
The output worker can insert digital silence on an underrun and counts that
condition; the station playback path checks the reported payload underruns.
Playback accounting is not an independent RF measurement or proof of a peer decode.

### Embedded render storage and drain

The [render mailbox](https://github.com/kg7hf/modem-firmware/blob/main/common/include/link/tx_render.h)
returns an address and count for samples in modem-owned storage. The board port
must make that storage visible to the consumer. It remains valid until the next
render request, so the station must not request another render while radio
transmission or uncertain cleanup still owns the previous samples.

The radio service copies successive parts into the USB output ring. The current
drain condition is that the submitted samples have left that ring, followed by
a fixed drain margin. It does not observe the radio's DAC or confirm RF delivery.
The margin is part of the integration and must be qualified with the device.
An empty software ring by itself is not a reason to free the rendered buffer.

The service retains operation ownership through checked unkey and restoration of
the receive arrangement. Only then does it release the operation and publish the
result. Whether scanning resumes depends on station state and operator intent;
finishing a sounding does not always mean resume scan.

## Recording and monitoring observe specific points

The PC Audio source can feed ALE, recording and monitoring independently:

- **RX recording** takes source samples before ALE RX software gain. Its format
  follows that source, including file replay when selected. Device-level gain
  can already have affected those samples.
- **Monitoring** takes its own copy, with its own level and output stream. The
  current monitor requires matching compatible PCM16 input/output formats; it
  does not provide arbitrary rate conversion.
- **TX recording** observes modem output accepted after TX software gain. It
  excludes monitor playback. A busy or rejected submission adds no recorded block.
- **Both** creates separate RX and TX WAV files. Stopping a recording detaches
  and finalizes its own track; it does not stop the station's Audio source.

The [TX tap](https://github.com/kg7hf/modem-terminal/blob/main/shared/audio/audio_tx_tap.hpp)
concatenates accepted burst samples without inserting the elapsed silence between
bursts. Its companion timing CSV records host acceptance and observed playback
outcomes. The WAV may include accepted samples from a later-aborted transmission;
it is not a recording of what the radio actually radiated. A slow recorder or
lost source can leave a partial recording, which must remain identified as partial.

These are PC Audio subscriptions. Selecting an embedded station does not deliver
its RX/TX PCM to the PC recorder or monitor. Recording that audio would require
an actual audio connection or a separate board feature; ALE1 supplies neither.

## Worked example: receive a sounding, then send one

Suppose the local source supplies a block beginning at frame 96,000 with 480
mono PCM16 frames. Its next contiguous block starts at 96,480. The fanout copies
that block into each admitted subscriber queue. The RX recorder retains the
source bytes; the ALE route applies its own gain and passes its copy to decoding.
A busy submission retains that adjusted copy without advancing the route twice.

If the operator retunes during the next interval, the ALE route excludes samples
around the tune boundary before admitting the new channel. The recorder can still
contain those raw samples. A later decode must carry the admitted receive context,
not whichever frequency the UI happens to show when the event is displayed.

When the operator requests a sounding, the station checks permission and current
channel readiness, renders the waveform, and completes radio preparation before
submitting it. If output is busy, the owner retains its position and services
other work before retrying. The TX recorder observes only the accepted blocks.
After final submission, the owner waits for playback completion and checked radio
cleanup. Only the resulting station state establishes what happened to that
operation; a filled WAV or a rendered waveform cannot do so.

On the embedded path, the equivalent samples travel through the board ring and
render mailbox. No sample block from this example crosses the PC control link.

## Stalls, loss and recovery

Progress matters even when every sample is zero. Valid silence can be healthy
capture; repeatedly polling an empty queue is not proof that capture advances.
The terminal's supervision reports capture, ingress and output progress separately.

Current terminal code includes an
[`AudioRecoveryPolicy`](https://github.com/kg7hf/modem-terminal/blob/main/shared/audio/audio_recovery.cpp)
and [controller recovery integration](https://github.com/kg7hf/modem-terminal/blob/main/apps/terminal/operator_controller.cpp).
It uses bounded reopen attempts and fresh-frame verification. When configured
outputs prevent a full reopen, it can try the same capture endpoint alone and
report output unavailable. A successful open without new samples is insufficient.

A newer operator Stop, Apply or Reconnect supersedes older recovery work. Scan
restoration requires retained scan intent, unchanged command context and current
admission/readiness; a manual hold is not automatically resumed. Recovery does
not replay an interrupted transmission or grant new TX authority. The current
checked-retirement path leaves TX disarmed. This is cooperative in-process
recovery, not a mechanism for forcibly replacing a wedged kernel driver.

On the embedded side, a transmission abort or audio failure still owes checked
unkey and receive restoration. The radio service retries cleanup within its bound
while retaining the request and buffer. Exhaustion faults the required task and
prevents watchdog feeding through the existing supervisor. A board reset does
not prove that an independently powered radio has unkeyed. The radio's own TX
timeout and startup unkey policy remain necessary. See the
[radio service guide](https://github.com/kg7hf/modem-firmware/blob/main/services/radio_host/README.md)
for the implementation and hardware limits.

## Follow the source and run the relevant checks

| Question | Source or tests |
|---|---|
| Are raw blocks, gaps and subscriber queues kept distinct? | [Audio fanout](https://github.com/kg7hf/modem-terminal/blob/main/shared/audio/audio_fanout.cpp) and [audio host tests](https://github.com/kg7hf/modem-terminal/blob/main/tests/standalone/st07b/audio_host_tests.cpp) |
| Are gain, channel boundaries and decoder submission ordered correctly? | [Live ALE route](https://github.com/kg7hf/modem-terminal/blob/main/shared/ale/live_audio_route.cpp) and [ALE provider](https://github.com/kg7hf/modem-terminal/blob/main/modules/waveform/ale/ale_module.cpp) |
| Do recorded bytes mean accepted output or completed playback? | [TX tap tests](https://github.com/kg7hf/modem-terminal/blob/main/tests/standalone/st07b/audio_tx_tap_tests.cpp) and [recording tests](https://github.com/kg7hf/modem-terminal/tree/main/tests/modules/recording) |
| Does recovery require fresh input and respect newer intent? | [Recovery policy tests](https://github.com/kg7hf/modem-terminal/blob/main/tests/standalone/st07b/audio_recovery_tests.cpp) and [controller tests](https://github.com/kg7hf/modem-terminal/tree/main/tests/apps/terminal) |
| Does failed embedded cleanup retain ownership and fault supervision? | [Radio service tests](https://github.com/kg7hf/modem-firmware/tree/main/services/radio_host/tests) |

Use the linked projects' [build and test instructions](../testing/release-sources.md)
for runnable commands. The current public Linux terminal package supports replay
and portable testing but has no live native Audio backend. Host tests check the
software contracts; device latency, physical unkey, sustained USB delivery and RF
interoperability require corresponding hardware measurements.
