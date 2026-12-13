# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Finding and identifying the tool binaries, and running them. Stdlib only.

The tools directory comes from the spec (tools.bin_dir, normally "$CAMPAIGN_BIN"). CAMPAIGN_EXTRA_PATH, when set, is put in front of PATH for every child process
(on the Windows dev PC it is the WinLibs bin directory the snapshot binaries need).
"""
from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path

from . import spec as specmod


class ToolError(RuntimeError):
    pass


def exe_name(name: str) -> str:
    return name + ".exe" if os.name == "nt" and not name.lower().endswith(".exe") else name


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def locate(spec: dict) -> dict:
    """Resolves every tool named in the spec to a file, records its sha256 and checks tools.expect_sha256. Returns {role: {"path", "sha256"}}."""
    tools = spec["tools"]
    bin_dir = Path(specmod.expand_env(tools["bin_dir"]))
    if not bin_dir.is_dir():
        raise ToolError(f"tools.bin_dir {bin_dir} is not a directory (is CAMPAIGN_BIN set?)")
    found = {}
    for role in ("tx", "resample", "channel", "decode", "rx_decode", "signal_lab"):
        name = tools.get(role)
        if not name:
            continue
        path = bin_dir / exe_name(name)
        if not path.is_file():
            raise ToolError(f"{role}: {path} not found")
        found[role] = {"path": str(path), "sha256": sha256_file(path)}
    for role, expected in tools["expect_sha256"].items():
        if role not in found:
            raise ToolError(f"expect_sha256 names {role!r}, which is not a tool of this spec")
        if found[role]["sha256"] != expected:
            raise ToolError(f"{role}: sha256 {found[role]['sha256']} is not the expected {expected}")
    return found


def child_env() -> dict:
    env = dict(os.environ)
    extra = env.get("CAMPAIGN_EXTRA_PATH")
    if extra:
        env["PATH"] = extra + os.pathsep + env.get("PATH", "")
    return env


def run(command: list, timeout: float | None = None) -> tuple[int, str]:
    """Runs a tool; returns (exit code, stdout + stderr as text). A missing or hung tool is a ToolError."""
    try:
        result = subprocess.run([str(part) for part in command], capture_output=True, text=True, env=child_env(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ToolError(f"{command[0]}: {error}") from error
    return result.returncode, result.stdout + result.stderr


def host_record() -> dict:
    # runner: the Actions runner that ran it (each machine builds its own tools, so a merged run names where every shard came from)
    return {"python": sys.version.split()[0], "python_executable": sys.executable, "platform": platform.platform(), "machine": platform.machine(), "cpu_count": os.cpu_count(),
            "campaign_bin": os.environ.get("CAMPAIGN_BIN"), "campaign_extra_path": bool(os.environ.get("CAMPAIGN_EXTRA_PATH")), "runner": os.environ.get("RUNNER_NAME", "")}
