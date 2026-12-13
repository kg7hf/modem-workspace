# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Clean TX file and channel rendering. Two chains, same recipe, selected by tools.chain in the spec:

  snapshot       tx -> resample to 8 kHz at -12 dB -> pathsim (8 kHz) -> resample to 48 kHz     (the lane's campaign recipe, with the snapshot tools)
  pathsim_chain  tx -> pathsim_chain --chain 48k in one program                                 (waveform-generator channel-sim; only after the trust gate has passed)

The commanded pathsim SNR is the delivered target plus snr_offset_db (the lane's governed -0.40 dB). Seeds are passed through; the render is a pure function of
(TX file, channel, commanded SNR, seed, tools).

A cell with an "interference" entry (pathsim_chain only) adds one signal_lab_render pass after the channel. The wanted signal stays pathsim's, so its channel and
noise match the Table rows; the interferer is set against the wanted signal's own channelled power R:

  R      the RMS of the same seed's render at REFERENCE_SNR_DB, over the clean TX's active span. pathsim's fading and its AWGN draw from one rand() stream, so a
         render without --snr is a different fade; at REFERENCE_SNR_DB the draws, and so the fade, are the same and the noise is 140 dB down.
  J/S    interferer power over R. The CW stage's ci_db is -J/S against the scenario's reference_rms, which is R.
  level  the entry's level_db is the pass's source_gain_db: the wanted signal's level relative to pathsim's output (W3 runs every point at exactly 1/32, -30.103 dB, so a +30 dB
         carrier does not clip and the level is the same at every J/S; SME 2026-11-15, after a control showed the live route depends on absolute level). The
         renderer scales the reference by the same gain, so J/S is unchanged. Type "none" is the control: the same pass at the same level with no carrier.
  checks clip_policy reject in every scenario (a clipped pass fails the burst), and the carrier's measured level (the sidecar's cw component RMS) within
         LEVEL_TOLERANCE_DB of 20 log10(R) + level + J/S, so a renderer that misread the reference cannot score a clean render at the wrong J/S.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from . import tools, wavio


def channel_args(channel: dict) -> list[str]:
    if channel["type"] == "awgn":
        return ["--direct"]
    return ["--spread", f"{channel['spread_hz']:g}", "--delay2", f"{channel['delay_ms']:g}", "--spread2", f"{channel['spread_hz']:g}"]


def commanded_snr(cell: dict) -> float:
    return cell["snr_db"] + cell["snr_offset_db"]


def prepare_clean(found: dict, chain: str, cell: dict, payload: bytes, work: Path) -> dict:
    """Writes the payload, the clean 48 kHz TX file and (snapshot chain) its 8 kHz version. Returns their paths."""
    work.mkdir(parents=True, exist_ok=True)
    payload_path = work / "payload.bin"
    payload_path.write_bytes(payload)
    clean48 = work / "clean-48k.wav"
    code, output = tools.run([found["tx"]["path"], cell["rate"], cell["interleave"], clean48, "--file", payload_path])
    if code != 0:
        raise tools.ToolError(f"tx failed for {cell['id']}: {output.strip()[:200]}")
    result = {"payload": payload_path, "clean48": clean48, "clean48_sha256": tools.sha256_file(clean48)}
    if cell.get("interference") is not None:
        result["span"] = active_span(clean48)
    if chain == "snapshot":
        clean8 = work / "clean-8k.wav"
        code, output = tools.run([found["resample"]["path"], clean48, clean8, "8000", "-12"])
        if code != 0:
            raise tools.ToolError(f"down-resample failed for {cell['id']}: {output.strip()[:200]}")
        result["clean8"] = clean8
    return result


REFERENCE_SNR_DB = 140.0
CW_RAMP_SECONDS = 0.01
LEVEL_TOLERANCE_DB = 0.5


def cw_stage(interference: dict) -> dict:
    """The signal_lab cw stage of a cell's interference entry: a steady carrier, a Rayleigh-faded one, or a triangular sweep."""
    stage = {"type": "cw", "ci_db": -float(interference["js_db"]), "ramp_seconds": CW_RAMP_SECONDS}
    if interference["variant"] == "swept":
        stage["frequency_sweep"] = {key: float(value) for key, value in interference["sweep"].items()}
    else:
        stage["frequency_hz"] = float(interference["frequency_hz"])
    if interference["variant"] == "faded":
        stage["fading"] = {"spread_hz": float(interference["spread_hz"])}
    return stage


def interference_scenario(interference: dict, seed: int, reference_rms: float) -> dict:
    """The one signal_lab scenario of a burst: the wanted signal at the entry's level, plus its carrier (none for the control)."""
    stages = [] if interference["type"] == "none" else [cw_stage(interference)]
    return {"schema": "signal-lab.scenario/1", "seed": seed, "source_gain_db": float(interference["level_db"]), "clip_policy": "reject",
            "reference_rms": reference_rms, "impairments": stages}


def active_span(path: Path) -> tuple[int, int]:
    """[first, last + 1) of the nonzero frames of a mono file: the clean TX's burst without its trailing silence."""
    _rate, _channels, _width, samples = wavio.read_wav(path)
    nonzero = [index for index, value in enumerate(samples) if value]
    if not nonzero:
        raise tools.ToolError(f"{path}: the clean TX is silent")
    return nonzero[0], nonzero[-1] + 1


def span_rms(path: Path, span: tuple[int, int]) -> float:
    """RMS over span as a fraction of full scale, the unit of signal_lab's reference_rms."""
    _rate, _channels, width, samples = wavio.read_wav(path)
    part = samples[span[0]:span[1]]
    if not part:
        raise tools.ToolError(f"{path}: the reference span {list(span)} is outside the render")
    return math.sqrt(sum(value * value for value in part) / len(part)) / float(1 << (8 * width - 1))


def pathsim_chain(found: dict, cell: dict, snr: str, seed: int, source: Path, out: Path) -> None:
    command = [found["channel"]["path"], *channel_args(cell["channel"]), "--snr", snr, "--seed", str(seed), source, out]
    code, output = tools.run(command)
    if code != 0:
        raise tools.ToolError(f"pathsim_chain failed ({cell['id']}, seed {seed}): {output.strip()[:200]}")


def interfere(found: dict, cell: dict, clean: dict, seed: int, wanted: Path, out48: Path, scratch: Path) -> dict:
    """The signal_lab pass: R from the reference render, then the interferer at the cell's J/S into out48. Returns the burst's interference record."""
    reference = scratch / "reference.wav"
    pathsim_chain(found, cell, f"{REFERENCE_SNR_DB:g}", seed, clean["clean48"], reference)
    span = tuple(clean.get("span") or active_span(clean["clean48"]))
    reference_rms = span_rms(reference, span)
    if not reference_rms > 0.0:
        raise tools.ToolError(f"{cell['id']}, seed {seed}: the wanted signal's reference RMS is zero")
    scenario = interference_scenario(cell["interference"], seed, reference_rms)
    scenario_path, sidecar_path = scratch / "interference.scenario.json", scratch / "interference.sidecar.json"
    scenario_path.write_text(json.dumps(scenario, indent=1), encoding="utf-8")
    command = [found["signal_lab"]["path"], "--scenario", scenario_path, "--source", wanted, "--output", out48, "--sidecar", sidecar_path]
    code, output = tools.run(command)
    if code != 0:
        raise tools.ToolError(f"signal_lab_render failed ({cell['id']}, seed {seed}): {output.strip()[:200]}")
    try:
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise tools.ToolError(f"{cell['id']}, seed {seed}: no readable signal_lab sidecar: {error}") from error
    if sidecar.get("clipped_samples"):
        raise tools.ToolError(f"{cell['id']}, seed {seed}: the interference pass clipped {sidecar['clipped_samples']} samples")
    entry = cell["interference"]
    record = {"type": entry["type"], "variant": entry.get("variant"), "js_db": entry.get("js_db"), "level_db": float(entry["level_db"]),
              "reference_rms": reference_rms, "reference_rms_dbfs": round(20.0 * math.log10(reference_rms), 4), "reference_span": list(span),
              "source_gain_db": scenario["source_gain_db"], "clip_policy": scenario["clip_policy"], "peak_dbfs": sidecar.get("peak_dbfs"),
              "output_digest": sidecar.get("output_digest")}
    if entry["type"] == "none":
        return record
    level = carrier_level(sidecar, reference_rms, scenario["source_gain_db"], float(entry["js_db"]), entry["variant"])
    if level["level_enforced"] and abs(level["deviation_db"]) > LEVEL_TOLERANCE_DB:
        raise tools.ToolError(f"{cell['id']}, seed {seed}: the carrier landed at {level['component_rms_dbfs']:.3f} dBFS, {level['deviation_db']:+.3f} dB from its "
                              f"J/S target of {level['target_rms_dbfs']:.3f} dBFS")
    return {**record, "ci_db": scenario["impairments"][0]["ci_db"], **level}


def carrier_level(sidecar: dict, reference_rms: float, gain_db: float, js_db: float, variant: str) -> dict:
    """The carrier's measured level (the renderer's cw component RMS) against its target, 20 log10(R) + gain + J/S dBFS. A wrong R renders cleanly at the wrong
    J/S, so a steady or swept carrier more than LEVEL_TOLERANCE_DB off its target fails the burst. A faded carrier's mean power over one realization is not its
    unfaded target, so its level is recorded, not enforced (the rule of wfg #65's chain driver for faded stations)."""
    stage = next((stage for stage in sidecar.get("stages", []) if stage.get("type") == "cw"), None)
    measured = None if stage is None else stage.get("component_rms_dbfs")
    if not isinstance(measured, (int, float)):
        raise tools.ToolError("the signal_lab sidecar reports no cw component level")
    target = 20.0 * math.log10(reference_rms) + gain_db + js_db
    return {"target_rms_dbfs": round(target, 4), "component_rms_dbfs": measured, "deviation_db": round(measured - target, 4), "level_enforced": variant != "faded"}


def render(found: dict, chain: str, cell: dict, clean: dict, seed: int, out48: Path, scratch: Path) -> dict | None:
    """Renders one burst through the channel into out48 (48 kHz). scratch is a directory for this burst's intermediate files, removed by the caller.
    Returns the burst's interference record for a cell with interference, else None."""
    snr = f"{commanded_snr(cell):g}"
    if chain == "pathsim_chain":
        if cell.get("interference") is None:
            pathsim_chain(found, cell, snr, seed, clean["clean48"], out48)
            return None
        scratch.mkdir(parents=True, exist_ok=True)
        wanted = scratch / "wanted.wav"
        pathsim_chain(found, cell, snr, seed, clean["clean48"], wanted)
        return interfere(found, cell, clean, seed, wanted, out48, scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    chan, out8 = scratch / "chan.wav", scratch / "out-8k.wav"
    code, output = tools.run([found["channel"]["path"], *channel_args(cell["channel"]), "--snr", snr, "--seed", str(seed), clean["clean8"], chan])
    if code != 0:
        raise tools.ToolError(f"pathsim failed ({cell['id']}, seed {seed}): {output.strip()[:200]}")
    rate, channels, width, samples = wavio.read_wav(chan)   # rewritten as plain PCM16, as the campaign scripts do, so renders stay byte-identical to theirs
    wavio.write_wav(out8, rate, samples, width, channels)
    code, output = tools.run([found["resample"]["path"], out8, out48, "48000"])
    if code != 0:
        raise tools.ToolError(f"up-resample failed ({cell['id']}, seed {seed}): {output.strip()[:200]}")
    return None
