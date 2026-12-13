#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Entry: merge the shards of one spec (run_offline.py --shard I/N) into the summary of the unsplit run. Stdlib only.

usage: merge_shards.py --spec SPEC.json --out OUTDIR SHARD_DIR [SHARD_DIR ...]
Each SHARD_DIR holds the summary.json and bursts.jsonl of one shard. The merge refuses to continue (exit 2, nothing written) unless
  - every shard was produced from this spec (sha256),
  - the shards are exactly 1..N of one N, each once,
  - no decode appears twice, and every decode the spec asks for is present (a partial matrix is never a result).
The shards may have been made with different tool binaries: each machine builds the measured revision itself (owner, 2026-10-22: building on every machine
is a portability test in itself). The merged summary records every shard's tools and host under `shard_tools`, and says when they differ.
Writes in OUTDIR: summary.json, summary.md, bursts.jsonl, as run_offline.py does for an unsplit run. Exit code as run_offline.py: 0 done, 1 an enforced gate failed, 2 a refused merge or
an infrastructure error in a burst.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import shards, spec as specmod, summary as summarymod  # noqa: E402


class MergeError(ValueError):
    pass


def load_shard(directory: Path) -> tuple[dict, list[dict]]:
    try:
        summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
        bursts = [json.loads(line) for line in (directory / "bursts.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, json.JSONDecodeError) as error:
        raise MergeError(f"{directory}: unreadable shard ({error})") from error
    if summary.get("schema") != "campaign.summary/1" or "index" not in (summary.get("shard") or {}):
        raise MergeError(f"{directory}: not the summary of a sharded run (run_offline.py --shard I/N)")
    return summary, bursts


def merge(spec: dict, spec_sha: str, loaded: list[tuple[Path, dict, list[dict]]]) -> dict:
    """The merged summary, or MergeError naming what is wrong."""
    if not loaded:
        raise MergeError("no shard given")
    count = loaded[0][1]["shard"]["count"]
    seen: dict[int, Path] = {}
    for directory, summary, _bursts in loaded:
        if summary["spec_sha256"] != spec_sha:
            raise MergeError(f"{directory}: made from another spec (sha256 {summary['spec_sha256'][:12]}, this spec {spec_sha[:12]})")
        if summary["shard"]["count"] != count:
            raise MergeError(f"{directory}: shard count {summary['shard']['count']}, the others {count}")
        index = summary["shard"]["index"]
        if index in seen:
            raise MergeError(f"shard {index} of {count} given twice ({seen[index]}, {directory})")
        seen[index] = directory
    missing = sorted(set(range(1, count + 1)) - set(seen))
    if missing:
        raise MergeError(f"shards missing: {missing} of {count}")
    shard_tools = {str(summary["shard"]["index"]): {"host": summary.get("host", {}).get("runner") or summary.get("host", {}).get("platform", ""),
                                                    "tools": {role: info["sha256"] for role, info in summary["tools"].items()}}
                   for _directory, summary, _bursts in loaded}
    bursts: list[dict] = []
    keys: set[tuple[str, int, str]] = set()
    for _directory, _summary, items in sorted(loaded, key=lambda entry: entry[1]["shard"]["index"]):
        for burst in items:
            key = summarymod.burst_key(burst)
            if key in keys:
                raise MergeError(f"decode {key} appears twice")
            keys.add(key)
            bursts.append(burst)
    absent = shards.expected_keys(spec) - keys
    extra = keys - shards.expected_keys(spec)
    if absent:
        raise MergeError(f"{len(absent)} decodes of the spec are missing, for example {sorted(absent)[:3]}")
    if extra:
        raise MergeError(f"{len(extra)} decodes are not in the spec, for example {sorted(extra)[:3]}")
    summaries = [summary for _directory, summary, _items in loaded]
    merged = summarymod.build(spec, spec_sha, loaded[0][1]["tools"], bursts, jobs=sum(s["jobs"] for s in summaries), started_utc=min(s["started_utc"] for s in summaries),
                              wall_seconds=max(s["wall_seconds"] for s in summaries), shard={"shards": count}, host=loaded[0][1]["host"])
    merged["shard_tools"] = shard_tools
    merged["tools_identical"] = len({json.dumps(entry["tools"], sort_keys=True) for entry in shard_tools.values()}) == 1
    return merged


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("shard_dirs", type=Path, nargs="+")
    a = ap.parse_args(argv)
    try:
        spec, spec_sha = specmod.load(a.spec)
        loaded = [(directory, *load_shard(directory)) for directory in a.shard_dirs]
        summary = merge(spec, spec_sha, loaded)
    except (specmod.SpecError, OSError, MergeError) as error:
        print(f"merge refused: {error}", file=sys.stderr)
        return 2
    a.out.mkdir(parents=True, exist_ok=True)
    with (a.out / "bursts.jsonl").open("w", encoding="utf-8") as sink:
        for burst in summary["bursts"]:
            sink.write(json.dumps(burst) + "\n")
    (a.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    (a.out / "summary.md").write_text(summarymod.markdown(summary), encoding="utf-8")
    print(f"{len(summary['bursts'])} decodes from {len(loaded)} shards, exit {summary['exit_code']}; {a.out / 'summary.md'}")
    return summary["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
