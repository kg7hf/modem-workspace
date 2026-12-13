<!--
Copyright (C) 2026 Paul R. Decker
SPDX-License-Identifier: GPL-3.0-or-later
-->

# One ALE screen, two station locations

[All explainers](README.md) | [Compatible sources and build guides](../testing/release-sources.md)

## The 50,000-foot view

The ALE screen describes a station: its identity, channel plan, receive state,
scan state, transmit permission, links and receptions. The operator selects
whether that station runs on the PC or on an embedded modem. The screen sends
station commands and displays station state in either case.

On the PC, the local station provider uses the selected Audio and Radio
providers. With an embedded modem, the remote station provider sends commands
and reads results over the serial control link. The board supplies its own
audio, radio control and execution environment. Audio does not travel over
that ALE1 control link.

```mermaid
flowchart TD
    UI["ALE screen"] --> Owner["Operator controller and worker"]
    Owner --> Runtime["StationRuntime: commands, results and state"]
    Runtime --> Local["Local station provider"]
    Runtime --> Remote["Remote station provider"]
    Local --> Engine["PC station engine"]
    Engine --> PCDevices["PC Audio and Radio providers"]
    Remote --> Wire["ALE1 serial control link"]
    Wire --> Board["Firmware endpoint and station"]
    Board --> BoardDevices["Board audio and radio services"]
    Engine --> Core["Shared modem-core ALE algorithms and link protocol"]
    Board --> Core
```

The two provider branches are alternatives for one selected station. The arrows
show dependencies and command flow, not additional threads or an audio path
through the PC. Results, snapshots and reception events return through the
selected provider. History and HFLINK reporting remain PC services.

## Plain-language explanation

Pressing **Scan** asks the selected station to scan its channel plan. It does
not ask the screen to tune each frequency. The station continues its work while
the screen displays updates.

For a local station, that work runs inside the terminal process. For an embedded
station, it runs on the board. Closing the terminal therefore has different
consequences: the local station loses its execution process; the embedded station
can continue if its configured controller-loss policy permits it and its power,
radio and audio remain available.

The shared interface keeps those differences out of the ALE controls. Device
setup still follows the selected location. Selecting a PC sound device cannot
configure an embedded modem's USB audio connection.

## What is shared, and where the integrations differ

The PC-facing contract is
[`AleStationProvider`](https://github.com/kg7hf/modem-terminal/blob/main/include/terminal/ale_station.hpp),
with bounded request, result, snapshot and event records in
[`ale_contract.hpp`](https://github.com/kg7hf/modem-terminal/blob/main/shared/station/ale_contract.hpp).
The module registry owns the provider's lifetime. One control owner accesses
its interface; Qt views send work through the controller and render copied state.

The current local implementation runs
[`LocalStation`](https://github.com/kg7hf/modem-terminal/blob/main/modules/station/ale_local/local_station.cpp)
and the terminal's portable
[`StationEngine`](https://github.com/kg7hf/modem-terminal/blob/main/shared/station/station_engine.hpp).
The engine requests device work through its environment rather than opening
sound devices or serial ports itself.

The embedded implementation has a separate
[`Endpoint`](https://github.com/kg7hf/modem-firmware/blob/main/services/ale_station/endpoint.cpp)
and [`Station`](https://github.com/kg7hf/modem-firmware/blob/main/services/ale_station/station.hpp)
integration. Its link handling uses modem-core's `Ale2GLinkStation`, as the PC
path does. These host wrappers have different scheduling and hardware
responsibilities. The current firmware does not compile the terminal's
`StationEngine` as its station wrapper. The shared core, interface contract and
wire rules define the common behavior; the host integrations must still be
checked against those rules. The modem-core algorithm layer has no Qt or UI
dependency; presentation belongs to modem-terminal.

The C++ provider interface is an in-process API. ALE1 is its explicitly encoded
wire representation for the remote path. C++ objects, pointers and Qt types are
not copied onto the wire. The board's negotiated capabilities determine which
operations and settings the remote provider can offer. A common UI does not
imply that every firmware version implements every feature.

| Responsibility | Local station | Embedded station |
|---|---|---|
| Operator controls and presentation | PC | PC |
| Station execution and device sequencing | PC station engine and host adapters | Firmware station and board services |
| Audio capture, playback and radio control | Selected PC providers | Board-owned devices and drivers |
| Station settings | Active provider state and PC persistence | Board active/saved records; PC reads and reconciles them |
| Backend choice and last COM port | PC preferences | PC preferences |
| Reception history and HFLINK queue | PC | PC |
| Behavior after losing the PC controller | Local shutdown path | Configured board controller-loss policy |

The [station architecture reference](https://github.com/kg7hf/modem-terminal/blob/main/docs/architecture/station.md)
describes `StationSession`, borrowed host services and checked provider retirement.
The [firmware service guide](https://github.com/kg7hf/modem-firmware/blob/main/services/ale_station/README.md)
describes the board integration.

## Worked example: start scanning

Assume a valid station address and channel plan, receive enabled, and a station
snapshot that offers Scan. For the embedded case, assume a negotiated connection
and no controller-loss hold. No transmission is required for this example.

1. **The operator selects Scan.** The controller queues the action for its worker.
   `StationRuntime` constructs the typed request from the current station state.
   A request carries a correlation identity and the binding/scope appropriate to
   the snapshot that authorized it.
2. **The provider admits or refuses the request.** Admission means that it copied
   the request and reserved its result storage. It does not confirm that the
   station has acted. If admission fails, no later result is promised for that
   refused submission.
3. **The selected station checks the request.** The local provider checks current
   authority before calling the engine. The remote provider encodes the request;
   the board endpoint checks session, scope and station readiness before handing
   it to the firmware station. A command prepared for an older session or channel
   context must not silently act on a replacement one.
4. **The station starts the scan operation.** On the PC, the environment connects
   station requests to the Radio and Audio providers. On the board, its station
   drives board services. Each side must observe its own tune/readiness results.
5. **Results and snapshots describe progress.** Starting a scan can complete as a
   command while tuning is still in progress. In the firmware, Scan start
   completion explicitly means the intent was admitted. The snapshot's scan phase
   and confirmed channel describe what the station has actually reached. A
   completed Scan command does not mean the whole channel list has been scanned.
6. **A reception becomes an event.** The station associates decoded traffic with
   its receive context. The PC reads events through the same provider interface
   and updates the operator display, local history and eligible reporting work.

The following diagram summarizes a successful Scan command. Result and state
delivery use the regular bounded service path; each arrow does not imply an
additional USB request or a new polling loop.

```mermaid
sequenceDiagram
    participant UI as ALE screen
    participant Worker as Controller worker and StationRuntime
    participant Provider as Selected station provider
    participant Station as Local adapter/engine<br/>or firmware endpoint/station
    UI->>Worker: Scan action
    Worker->>Provider: submit(request with correlation and scope)
    Provider-->>Worker: Provider admission
    alt Local backend
        Provider->>Station: Dispatch through local station adapter
    else Embedded backend
        Provider->>Station: Encode and send ALE1 Scan
    end
    Station->>Station: Check authority and admit scan intent
    Station-->>Provider: Station result
    Provider-->>Worker: poll_results(correlation and outcome)
    Note over Station: Tuning and scan work continue
    Station-->>Provider: Observed scan phase and confirmed channel
    Provider-->>Worker: copy_snapshot(revision and freshness)
    Worker-->>UI: Display copied state and available actions
```

The UI should use the current action availability and its reason when a command
is unavailable. It should not infer readiness from the previous button press or
from the presence of a COM port. See the
[station command reference](https://github.com/kg7hf/modem-terminal/blob/main/docs/reference/station-commands.md).

## Commands, snapshots and events answer different questions

| Surface | Question it answers | Integration rule |
|---|---|---|
| `info()` | Which provider is present, and what does it offer? | Respect capabilities and connection state. |
| `submit()` / `poll_results()` | Was this particular request admitted, and what outcome was reported? | Preserve correlation; distinguish provider admission, station acceptance and final outcome. |
| `copy_snapshot()` | What state can the provider currently describe? | Respect revision and freshness; stale data is not current confirmation. |
| `read_events()` | What happened since this reader's cursor? | Process event identity, gaps and reset indications. |
| `request_detach()` / `lifecycle()` | Has this provider relinquished its resources, and what is known about the station? | Transport closure alone cannot establish a remote station's stopped state. |

Snapshots can repeat without representing new traffic. Events have a reader
cursor and finite retention; a slow reader cannot require the station to keep
unbounded history. Device/boot identity and sequence prevent duplicates and
identify when the old cursor no longer applies.

The embedded modem retains a bounded event history. The PC maintains the durable
reception log. Live delivery and recovered history are kept distinct, so replaying
saved receptions does not automatically send them to HFLINK as new traffic.
Neither a received event nor a queued report proves the reporting server accepted
it. UTC mapping and event timestamps are part of the remote contract; PC arrival
time must not be substituted for the time of an RF reception.

## A lost reply is different from a lost controller

Suppose the board takes a command but its final reply never reaches the PC.
The PC may have no way to determine whether the operation ran. The remote client
reports an unknown outcome and does not automatically repeat the command.
An individual request timeout leaves the session connected. The board may still
be finishing the operation, so a later command can legitimately return busy.

Heartbeat and transport failure have different consequences. They end control
of the session and invoke the board's configured controller-loss policy:

| Policy | Board behavior after controller loss |
|---|---|
| Continue | Continues station operation under existing permissions and readiness. |
| Receive only | Keeps receive/scan operation, holds TX, and ends active link/transmit work through cleanup. |
| Stop ALE | Stops receive/scan, ends active link/transmit work through cleanup, and holds until explicitly resumed. |

The explicit **Resume after connection loss** action clears the applicable hold;
reconnection by itself does not. Resume re-evaluates readiness, so restoring
receive intent does not guarantee that a scan can restart. Link inactivity is a
separate protocol timer and does not replace controller-loss handling.

A clean disconnect still relinquishes controller authority. Queued StopAle or
Disable TX work gets a bounded chance to finish before Detach. If that cleanup
cannot be confirmed, its outcome remains rejected or unknown as appropriate;
the PC must not claim that closing the port disabled transmit. The
[serial backend reference](https://github.com/kg7hf/modem-terminal/blob/main/docs/reference/serial-backend.md)
defines deadlines, partial writes, cleanup ordering and heartbeat behavior.
Use the regular owner service cadence rather than adding a tight retry loop.

## Settings and lifetime belong to the selected station

A saved PC preference selects a backend and remembers a port. It is separate
from the station's active and durable settings records. For an embedded station,
read the board's settings and radio catalog, reconcile differences, and apply
supported changes deliberately. The Radio view configures the selected station;
a USB audio or serial adapter does not identify the radio protocol behind it.

`StationSession` retires the old provider before replacing it. The local provider
borrows PC host services that must remain alive until checked cleanup completes.
The embedded provider has no borrowed PC Audio/Radio bundle. Local shutdown stops
its owned station; remote detach leaves board behavior to the loss policy. See
[provider ownership](https://github.com/kg7hf/modem-terminal/blob/main/docs/reference/providers.md)
and the [operator guide](https://github.com/kg7hf/modem-terminal/blob/main/docs/operator.md)
for the API and setup sequences.

## Follow the implementation and its tests

- [StationRuntime](https://github.com/kg7hf/modem-terminal/blob/main/apps/terminal/station_runtime.cpp):
  builds requests and maps results, snapshots and events into application state.
- [Local station tests](https://github.com/kg7hf/modem-terminal/blob/main/tests/modules/station/ale_local/local_station_tests.cpp)
  and [station engine tests](https://github.com/kg7hf/modem-terminal/blob/main/tests/shared/station/station_engine_tests.cpp):
  admission, station actions and host interaction.
- [Remote client tests](https://github.com/kg7hf/modem-terminal/tree/main/tests/modules/station/ale_remote):
  framing, partial delivery, request outcomes, session changes and disconnect.
- [Firmware station tests](https://github.com/kg7hf/modem-firmware/tree/main/services/ale_station/tests):
  the board-side station with simulated devices and shared core protocol behavior.
- [ALE1 reference](https://github.com/kg7hf/modem-terminal/blob/main/docs/reference/ale1-wire.md):
  exact fields, versions, identities and operation semantics.
- [2G ALE algorithm explainers](https://github.com/kg7hf/modem-core/blob/main/modem/m141/README.md):
  words, coding, reception, framing and link exchanges underneath the station.

To investigate a failure, trace the same request through admission, station
outcome and snapshot state before changing the UI. For example, compare a
successful scan start, a refused stale request and a scan that starts but later
fails a tune. They can produce different results while the operator pressed the
same button. Use the linked test and build guides for reproducible software
checks. Device timing, radio readback and RF interoperability require their
corresponding hardware measurements.
