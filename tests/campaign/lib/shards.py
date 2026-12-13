# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Shards of one spec: a deterministic partition of the burst list, so shards can run on different machines and merge back into the unsplit result. Stdlib only."""
from __future__ import annotations

from . import spec as specmod


class ShardError(ValueError):
    pass


def parse(text: str) -> tuple[int, int]:
    """'I/N' with 1 <= I <= N -> (I, N)."""
    try:
        index, count = (int(part) for part in text.split("/", 1))
    except ValueError as error:
        raise ShardError(f"--shard must look like I/N, got {text!r}") from error
    if not 1 <= index <= count:
        raise ShardError(f"--shard {text}: need 1 <= I <= N")
    return index, count


def plan(spec: dict) -> list[tuple[dict, int]]:
    """Every (cell, seed) of the spec in spec order."""
    return [(cell, seed) for cell in spec["cells"] for seed in specmod.seeds_of(cell)]


def select(tasks: list, index: int, count: int) -> list:
    """Shard `index` of `count`: the tasks whose position is congruent to index - 1 modulo count. Every task is in exactly one shard, and each cell's seeds spread across the
    shards, so shards cost about the same even when cells cost very different amounts."""
    return [task for position, task in enumerate(tasks) if position % count == index - 1]


def expected_keys(spec: dict) -> set[tuple[str, int, str]]:
    """(cell id, seed, decoder name) of every decode the spec asks for."""
    return {(cell["id"], seed, decoder["name"]) for cell, seed in plan(spec) for decoder in specmod.cell_decoders(spec, cell)}
