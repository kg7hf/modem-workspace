#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Validate and score a retained PathSim / RT1170 prepared-file campaign."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

from lib.prepared import Evidence, EvidenceError, audit, markdown, require


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--evidence-root", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path, help="new directory outside repositories")
    args = parser.parse_args(argv)
    output, root = args.out.resolve(), args.evidence_root.resolve()
    try:
        require(root.is_dir(), "evidence root must exist")
        require(not output.exists(), "output directory already exists; choose a fresh run directory")
        require(not root.is_relative_to(output), "output cannot contain the evidence root")
        require(not args.spec.resolve().is_relative_to(output), "output cannot contain the spec")
        require(not any((p / ".git").exists() for p in (output, *output.parents)),
                "output must be outside repositories")
        output.mkdir(parents=True)
    except (OSError, EvidenceError) as error:
        print(f"prepared comparison: {error}", file=sys.stderr)
        return 2
    evidence = Evidence(root)
    provenance = {"started_at_utc": datetime.now(timezone.utc).isoformat(),
                  "evidence_root": str(root), "spec_path": str(args.spec.resolve()),
                  "python": sys.version, "tool_sha256": {}}
    for path in (Path(__file__), Path(__file__).parent / "lib" / "prepared.py"):
        provenance["tool_sha256"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        data = args.spec.read_bytes()
        provenance["spec_sha256"] = hashlib.sha256(data).hexdigest()
        (output / "spec.json").write_bytes(data)
        result = audit(json.loads(data.decode("utf-8-sig")), evidence)
        status = 0 if result["outcome"] == "passed" else 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
        result = {"schema": "prepared-comparison.summary/1", "campaign": args.spec.stem,
                  "outcome": "invalid_evidence", "error": str(error)}
        status = 2
    result["audit"] = provenance
    result["audit"]["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    try:
        (output / "evidence-sha256.json").write_text(json.dumps(evidence.hashes, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (output / "summary.md").write_text(markdown(result), encoding="utf-8")
        # JSON is written last: a complete summary is the completion marker.
        temporary = output / "summary.json.tmp"
        temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        temporary.replace(output / "summary.json")
    except OSError as error:
        print(f"prepared comparison: cannot retain results: {error}", file=sys.stderr)
        return 2
    print(f"{result['outcome']}: {output / 'summary.md'}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
