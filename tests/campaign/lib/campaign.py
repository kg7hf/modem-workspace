# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Shared steps of the offline entry points: payload and clean TX per cell, one burst rendered and decoded. Stdlib only."""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from . import channel, decoders, payloads, spec as specmod, tools


def cell_payload(cell: dict) -> bytes:
    p = cell["payload"]
    return payloads.make(p["kind"], p["bytes"], p.get("seed"))


def expected_mode(cell: dict) -> str:
    return f"{cell['rate']}/{cell['interleave']}"


def prepare_cells(spec: dict, found: dict, work: Path, only: set[str] | None = None) -> dict:
    """{cell id: (payload bytes, clean-file paths)}; the clean TX files are made once per cell."""
    chain = spec["tools"]["chain"]
    out = {}
    for cell in spec["cells"]:
        if only is not None and cell["id"] not in only:
            continue
        payload = cell_payload(cell)
        out[cell["id"]] = (payload, channel.prepare_clean(found, chain, cell, payload, work / "cells" / cell["id"]))
    return out


def error_records(spec: dict, cell: dict, seed: int, payload: bytes, error: Exception) -> list[dict]:
    return [{"cell": cell["id"], "seed": seed, "decoder": decoder["name"], "exact": False, "exact_bytes": False, "bytes": 0, "bit_errors": 8 * len(payload), "compared_bits": 0,
             "missing_bytes": len(payload), "extra_bytes": 0, "error": str(error)} for decoder in specmod.cell_decoders(spec, cell)]


def render_one(found: dict, spec: dict, cell: dict, clean: dict, seed: int, work: Path) -> tuple[Path, float, dict | None]:
    """Renders one burst through the channel; returns (48 kHz file, seconds, the interference record or None). The caller deletes or keeps the file."""
    tag = f"{cell['id']}-{seed}"
    scratch = work / "scratch" / tag
    out48 = work / "renders" / f"{tag}-48k.wav"
    out48.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    try:
        interference = channel.render(found, spec["tools"]["chain"], cell, clean, seed, out48, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return out48, time.monotonic() - t0, interference


def burst_task(found: dict, spec: dict, cell: dict, clean: dict, payload: bytes, seed: int, work: Path, out: Path, keep_renders: bool = False, keep_failed: bool = False) -> list[dict]:
    """Render one burst and decode it with every decoder of the spec. Returns one record per decoder; a tool failure becomes an error record (infrastructure)."""
    tag = f"{cell['id']}-{seed}"
    records: list[dict] = []
    out48 = None
    try:
        out48, render_seconds, interference = render_one(found, spec, cell, clean, seed, work)
        render_sha = tools.sha256_file(out48)
        for decoder in specmod.cell_decoders(spec, cell):
            t1 = time.monotonic()
            result = decoders.decode(found, decoder, out48, clean["payload"], payload, expected_mode(cell), out / "logs", tag, spec.get("maximum_payload_octets"))
            result.update({"cell": cell["id"], "seed": seed, "snr_commanded": channel.commanded_snr(cell), "render_sha256": render_sha, "clean_sha256": clean["clean48_sha256"],
                           "seconds_render": round(render_seconds, 2), "seconds_decode": round(time.monotonic() - t1, 2)})
            if interference is not None:
                result["interference"] = interference
            records.append(result)
    except tools.ToolError as error:
        records = error_records(spec, cell, seed, payload, error)
    finally:
        failed = any(not r.get("exact") for r in records)
        if out48 is not None and out48.exists():
            if keep_renders or (keep_failed and failed):
                kept = out / "renders"
                kept.mkdir(parents=True, exist_ok=True)
                shutil.move(str(out48), str(kept / out48.name))
            else:
                out48.unlink()
    return records
