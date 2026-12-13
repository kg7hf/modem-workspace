# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Stored inputs of the gap tests: path expansion from the environment and sha256 verification (stdlib only).

A spec names its stored inputs (renders, payloads) relative to `inputs_dir`, normally `$CAMPAIGN_INPUTS`, and pins each with a sha256. A runner refuses to start on a missing
variable, a missing file or a hash that does not match: the test must say exactly which bytes it consumed.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


class InputError(Exception):
    """A setup problem (exit 2): never a test outcome."""


def expand(text: str) -> str:
    """Expands $VAR / ${VAR}; an unset variable is an error, not an empty string."""
    result = os.path.expandvars(text)
    if "$" in result:
        raise InputError(f"unset environment variable in {text!r}")
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stored_input(base: str, relative: str, expected_sha256: str | None, what: str) -> Path:
    """Returns base/relative after checking it exists and, when pinned, that its sha256 matches."""
    path = Path(expand(base)) / relative
    if not path.is_file():
        raise InputError(f"{what}: {path} does not exist")
    if expected_sha256 is not None and sha256_file(path) != expected_sha256:
        raise InputError(f"{what}: {path} does not match its pinned sha256")
    return path


def tool(name: str, bin_dir: str | None = None) -> Path:
    """A tool in $CAMPAIGN_BIN (or bin_dir), with or without .exe."""
    base = Path(expand(bin_dir or "$CAMPAIGN_BIN"))
    for candidate in (base / name, base / f"{name}.exe"):
        if candidate.is_file():
            return candidate
    raise InputError(f"tool {name} not found in {base}")


def extra_path() -> str:
    """PATH prefix for the children (the WinLibs runtime on the Windows dev PC)."""
    return os.environ.get("CAMPAIGN_EXTRA_PATH", "")


def child_environment(**extra: str) -> dict[str, str]:
    environment = dict(os.environ, **extra)
    prefix = extra_path()
    if prefix:
        environment["PATH"] = prefix + os.pathsep + environment.get("PATH", "")
    return environment
