# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Spec loading and validation, stdlib only. The JSON files in schemas/ document the same shape; this module is what enforces it."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

SPEC_SCHEMA = "campaign.spec/1"
RATES = {"75", "150", "300", "600", "1200", "2400", "4800"}
INTERLEAVES = {"short", "long", "ultra-short", "zero"}
# Each waveform family's modes, as its TX tool and its decoder's mode= line spell them. A spec names its family (spec["waveform"],
# m110a by default): 110A serial tone, 110B Appendix C (rate 3200-9600, interleaver Ultra Short 1 frame .. Very Long 72 frames),
# or 110D Appendix D at 3 kHz (rate = WID 0-13).
APPENDIX_C_RATES = {"3200", "4800", "6400", "8000", "9600"}
APPENDIX_C_INTERLEAVES = {"US", "VS", "S", "M", "L", "VL"}
# 110D Appendix D (3 kHz): the rate is the waveform ID (Table D-II, WID 0-13), the interleaver Table D-XXXVII's four.
APPENDIX_D_RATES = {str(wid) for wid in range(14)}
APPENDIX_D_INTERLEAVES = {"ultra-short", "short", "medium", "long"}
WAVEFORMS = {"m110a": (RATES, INTERLEAVES), "m110b": (APPENDIX_C_RATES, APPENDIX_C_INTERLEAVES), "m110d": (APPENDIX_D_RATES, APPENDIX_D_INTERLEAVES)}
CHANNEL_ALIASES = {"moderate": {"type": "fading", "delay_ms": 1.0, "spread_hz": 0.5}}


class SpecError(ValueError):
    pass


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise SpecError(message)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def canonical_channel(channel: dict, where: str) -> dict:
    _need(isinstance(channel, dict) and "type" in channel, f"{where}: channel needs a type")
    kind = channel["type"]
    if kind in CHANNEL_ALIASES:
        return dict(CHANNEL_ALIASES[kind])
    if kind == "awgn":
        return {"type": "awgn"}
    _need(kind == "fading", f"{where}: unknown channel type {kind!r} (fading, moderate, awgn)")
    _need(_is_number(channel.get("delay_ms")) and _is_number(channel.get("spread_hz")), f"{where}: fading needs numeric delay_ms and spread_hz")
    return {"type": "fading", "delay_ms": float(channel["delay_ms"]), "spread_hz": float(channel["spread_hz"])}


CW_VARIANTS = ("steady", "faded", "swept")
JS_LIMIT_DB = 60.0
LEVEL_LIMIT_DB = -60.0


def canonical_interference(entry: dict, where: str) -> dict:
    """A cell's interferer (W3 CW, design modem.ci.performance-report): {type: cw, variant, js_db, level_db, frequency_hz (steady, faded), spread_hz (faded),
    sweep {low_hz, high_hz, slope_hz_per_second} (swept)}, or the control {type: none, level_db}: the same pass with no carrier. J/S is the interferer's power
    over the wanted signal's channelled power, in dB; level_db is the wanted signal's gain in the pass, 0 down to LEVEL_LIMIT_DB."""
    _need(isinstance(entry, dict) and entry.get("type") in ("cw", "none"), f"{where}: interference needs type 'cw' or 'none' (the no-carrier control)")
    _need(_is_number(entry.get("level_db")) and LEVEL_LIMIT_DB <= entry["level_db"] <= 0, f"{where}: interference level_db must be a number from {LEVEL_LIMIT_DB:g} to 0")
    if entry["type"] == "none":
        _need(set(entry) == {"type", "level_db"}, f"{where}: the no-carrier control takes only type and level_db")
        return {"type": "none", "level_db": float(entry["level_db"])}
    variant = entry.get("variant")
    _need(variant in CW_VARIANTS, f"{where}: interference variant must be one of {list(CW_VARIANTS)}")
    allowed = {"type", "variant", "js_db", "level_db"} | ({"sweep"} if variant == "swept" else {"frequency_hz"}) | ({"spread_hz"} if variant == "faded" else set())
    unknown = sorted(set(entry) - allowed)
    _need(not unknown, f"{where}: interference {variant} does not take {unknown}")
    _need(_is_number(entry.get("js_db")) and abs(entry["js_db"]) <= JS_LIMIT_DB, f"{where}: interference js_db must be a number within +/-{JS_LIMIT_DB:g} dB")
    out = {"type": "cw", "variant": variant, "js_db": float(entry["js_db"]), "level_db": float(entry["level_db"])}
    if variant == "swept":
        sweep = entry.get("sweep")
        _need(isinstance(sweep, dict) and set(sweep) == {"low_hz", "high_hz", "slope_hz_per_second"} and all(_is_number(v) for v in sweep.values())
              and 1 <= sweep["low_hz"] < sweep["high_hz"] <= 23999 and sweep["slope_hz_per_second"] > 0,
              f"{where}: a swept carrier needs sweep {{low_hz, high_hz, slope_hz_per_second}}, 1 <= low < high <= 23999, slope > 0")
        out["sweep"] = {key: float(sweep[key]) for key in ("low_hz", "high_hz", "slope_hz_per_second")}
    else:
        _need(_is_number(entry.get("frequency_hz")) and 1 <= entry["frequency_hz"] <= 23999, f"{where}: interference frequency_hz must be 1..23999")
        out["frequency_hz"] = float(entry["frequency_hz"])
    if variant == "faded":
        _need(_is_number(entry.get("spread_hz")) and 0.1 <= entry["spread_hz"] <= 10, f"{where}: a faded carrier needs spread_hz 0.1..10")
        out["spread_hz"] = float(entry["spread_hz"])
    return out


def validate(spec: dict) -> dict:
    """Checks the spec and returns it with defaults filled in and channels in canonical form."""
    _need(isinstance(spec, dict), "the spec must be a JSON object")
    _need(spec.get("schema") == SPEC_SCHEMA, f"schema must be {SPEC_SCHEMA!r}")
    _need(isinstance(spec.get("name"), str) and spec["name"], "name is required")
    tools = spec.get("tools")
    _need(isinstance(tools, dict), "tools is required")
    replay = spec.get("replay")
    for key in ("bin_dir", "tx") + (() if replay is not None else ("decode",)):
        _need(isinstance(tools.get(key), str) and tools[key], f"tools.{key} is required")
    tools.setdefault("chain", "snapshot")
    _need(tools["chain"] in ("snapshot", "pathsim_chain"), "tools.chain must be 'snapshot' or 'pathsim_chain'")
    if tools["chain"] == "snapshot":
        for key in ("resample", "channel"):
            _need(isinstance(tools.get(key), str) and tools[key], f"tools.{key} is required for chain 'snapshot'")
    else:
        _need(isinstance(tools.get("channel"), str) and tools["channel"], "tools.channel (pathsim_chain) is required for chain 'pathsim_chain'")
    tools.setdefault("expect_sha256", {})
    _need(isinstance(tools["expect_sha256"], dict), "tools.expect_sha256 must be an object")
    decoders = spec.get("decoders", [] if replay is not None else None)
    _need(isinstance(decoders, list) and (decoders or replay is not None), "decoders must be a non-empty list")
    spec["decoders"] = decoders
    names = set()
    for decoder in decoders:
        _need(isinstance(decoder, dict) and isinstance(decoder.get("name"), str) and isinstance(decoder.get("args"), list), "each decoder needs a name and an args list")
        _need(all(isinstance(arg, str) for arg in decoder["args"]), f"decoder {decoder['name']}: args must be strings")
        _need(decoder["name"] not in names, f"duplicate decoder {decoder['name']!r}")
        names.add(decoder["name"])
        role = decoder.setdefault("tool", "decode")
        _need(role in ("decode", "rx_decode"), f"decoder {decoder['name']}: tool must be 'decode' (the app decoder) or 'rx_decode' (the whole-block reference decoder)")
        _need(role == "decode" or (isinstance(tools.get("rx_decode"), str) and tools["rx_decode"]), f"decoder {decoder['name']}: tool 'rx_decode' needs tools.rx_decode (the binary's name)")
    waveform = spec.setdefault("waveform", "m110a")
    _need(waveform in WAVEFORMS, f"waveform must be one of {sorted(WAVEFORMS)}")
    rates, interleaves = WAVEFORMS[waveform]
    cells = spec.get("cells")
    _need(isinstance(cells, list) and cells, "cells must be a non-empty list")
    ids = set()
    for cell in cells:
        _need(isinstance(cell, dict) and isinstance(cell.get("id"), str) and cell["id"], "each cell needs an id")
        where = f"cell {cell['id']}"
        _need(cell["id"] not in ids, f"duplicate cell id {cell['id']!r}")
        ids.add(cell["id"])
        _need(cell.get("rate") in rates, f"{where}: rate must be one of {sorted(rates)} (a string) for waveform {waveform}")
        _need(cell.get("interleave") in interleaves, f"{where}: interleave must be one of {sorted(interleaves)} for waveform {waveform}")
        payload = cell.get("payload")
        _need(isinstance(payload, dict) and payload.get("kind") in ("pn11", "ramp", "xorshift") and isinstance(payload.get("bytes"), int) and payload["bytes"] > 0, f"{where}: payload needs kind (pn11|ramp|xorshift) and bytes > 0")
        cell["channel"] = canonical_channel(cell.get("channel"), where)
        _need(_is_number(cell.get("snr_db")), f"{where}: snr_db is required")
        cell.setdefault("snr_offset_db", -0.40)
        _need(_is_number(cell["snr_offset_db"]), f"{where}: snr_offset_db must be a number")
        if cell.get("interference") is not None:
            _need(tools["chain"] == "pathsim_chain", f"{where}: interference needs tools.chain 'pathsim_chain' (the signal_lab pass follows pathsim_chain's render)")
            _need(isinstance(tools.get("signal_lab"), str) and tools["signal_lab"], f"{where}: interference needs tools.signal_lab (signal_lab_render)")
            cell["interference"] = canonical_interference(cell["interference"], where)
        cell.setdefault("clock_ppm", 0)
        _need(cell["clock_ppm"] == 0, f"{where}: clock_ppm != 0 needs the clock resampler, which version 1 does not have")
        target = cell.get("target_ber")
        _need(target is None or (_is_number(target) and target > 0), f"{where}: target_ber must be a positive number")
        listed = cell.get("decoders")
        _need(listed is None or (isinstance(listed, list) and listed and all(isinstance(name, str) and name in names for name in listed) and len(set(listed)) == len(listed)),
              f"{where}: decoders must be a non-empty list of distinct decoder names of the spec ({sorted(names)})")
        seeds = cell.get("seeds")
        _need(isinstance(seeds, dict) and isinstance(seeds.get("start"), int) and isinstance(seeds.get("count"), int) and seeds["count"] >= 0, f"{where}: seeds needs start and count")
        seeds.setdefault("extra", [])
        _need(isinstance(seeds["extra"], list) and all(isinstance(s, int) for s in seeds["extra"]), f"{where}: seeds.extra must be a list of integers")
    cap = spec.get("maximum_payload_octets")
    if cap is not None:
        _need(isinstance(cap, int) and not isinstance(cap, bool) and cap > 0, "maximum_payload_octets must be a positive integer")
        for cell in cells:
            _need(cell["payload"]["bytes"] <= cap, f"cell {cell['id']}: maximum_payload_octets {cap} is below the payload length {cell['payload']['bytes']}")
    spec.setdefault("gates", [])
    spec.setdefault("gates_mode", "record")
    _need(spec["gates_mode"] in ("record", "enforce"), "gates_mode must be 'record' or 'enforce'")
    for gate in spec["gates"]:
        _need(isinstance(gate, dict) and gate.get("cell") in ids and isinstance(gate.get("min_exact"), int), "each gate needs a known cell and an integer min_exact")
    if replay is not None:
        validate_replay(replay)
    return spec


def validate_replay(replay: dict) -> None:
    """The optional replay section: how run_replay.py drives the terminal host (file source, real time, serial)."""
    _need(isinstance(replay, dict), "replay must be an object")
    _need(isinstance(replay.get("host_exe"), str) and replay["host_exe"], "replay.host_exe is required")
    if "host_sha256" in replay:
        _need(isinstance(replay["host_sha256"], str) and len(replay["host_sha256"]) == 64, "replay.host_sha256 must be 64 hex digits")
    for key, default in (("lead_seconds", 6.0), ("after_seconds", 12.0), ("final_done_grace_seconds", 1.0), ("cap_seconds", 60.0)):
        replay.setdefault(key, default)
        _need(_is_number(replay[key]) and replay[key] >= 0, f"replay.{key} must be a number >= 0")
    replay.setdefault("base_port", 23000)
    _need(isinstance(replay["base_port"], int) and 1024 <= replay["base_port"] < 65000, "replay.base_port must be an integer in 1024..64999")
    replay.setdefault("conf", {"receive_engine": "turbo"})
    replay.setdefault("host_prefix", [])
    _need(isinstance(replay["host_prefix"], list) and all(isinstance(part, str) for part in replay["host_prefix"]), "replay.host_prefix must be a list of strings")
    _need(isinstance(replay["conf"], dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in replay["conf"].items()), "replay.conf must map strings to strings")
    columns = replay.get("columns")
    _need(isinstance(columns, list) and columns, "replay.columns must be a non-empty list")
    seen = set()
    for column in columns:
        _need(isinstance(column, dict) and isinstance(column.get("name"), str) and column["name"], "each replay column needs a name")
        _need(column["name"] not in seen, f"duplicate replay column {column['name']!r}")
        seen.add(column["name"])
        column.setdefault("conf", {})
        _need(isinstance(column["conf"], dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in column["conf"].items()), f"replay column {column['name']}: conf must map strings to strings")


def load(path: str | Path) -> tuple[dict, str]:
    """Returns (validated spec, sha256 of the file's bytes)."""
    raw = Path(path).read_bytes()
    try:
        spec = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SpecError(f"{path}: not valid JSON: {error}") from error
    return validate(spec), hashlib.sha256(raw).hexdigest()


def cell_decoders(spec: dict, cell: dict) -> list[dict]:
    """The decoders that decode this cell: the cell's own `decoders` list when it has one, else every decoder of the spec."""
    wanted = cell.get("decoders")
    return [decoder for decoder in spec["decoders"] if wanted is None or decoder["name"] in wanted]


def cell_targets(spec: dict) -> dict[str, float]:
    """{cell id: target BER} for the cells that name one (the Table verdict is computed for these)."""
    return {cell["id"]: float(cell["target_ber"]) for cell in spec["cells"] if cell.get("target_ber") is not None}


def seeds_of(cell: dict) -> list[int]:
    start, count = cell["seeds"]["start"], cell["seeds"]["count"]
    seeds = list(range(start, start + count))
    for extra in cell["seeds"]["extra"]:
        if extra not in seeds:
            seeds.append(extra)
    return seeds


def expand_env(text: str) -> str:
    """$NAME and ${NAME} from the environment; an unset name is an error, not an empty string."""
    out = os.path.expandvars(text)
    _need("$" not in out, f"unset environment variable in {text!r}")
    return out
