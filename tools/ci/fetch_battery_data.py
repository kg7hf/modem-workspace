#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Fetch the selected terminal's immutable validation archive before building."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

REPOSITORY = "kg7hf/modem-terminal-full"
CACHE = Path("/work/validation-data-archives")
TOKEN_HINT = "VALIDATION_DATA_READ_TOKEN with Contents: read on kg7hf/modem-terminal-full"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def read_metadata(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 4 * 1024 * 1024,
            f"invalid validation metadata: {path.name}")
    return path.read_text(encoding="utf-8")


def terminal_harness(terminal):
    """Resolve the harness from this terminal snapshot, preferring its legacy tree.

    Historical revisions used tests/system. Never fall back when a relocated
    harness exists but is incomplete: that would hide a broken source revision.
    Metadata and script validation remain with the callers that consume them.
    """
    terminal = Path(terminal)
    relocated = terminal / "legacy/tests/system"
    if relocated.exists() or relocated.is_symlink():
        require(relocated.is_dir() and not relocated.is_symlink(),
                "invalid relocated terminal system harness")
        return relocated
    historical = terminal / "tests/system"
    require(historical.is_dir() and not historical.is_symlink(),
            "terminal system harness missing (legacy/tests/system or historical tests/system)")
    return historical


def selection(harness):
    """Read selected source as data; never import its Python with a release token."""
    tags = set()
    manifests = sorted((harness / "data").glob("*.csv"))
    require(bool(manifests), "no validation card manifests")
    for manifest in manifests:
        values = [line.partition("=")[2].strip() for line in read_metadata(manifest).splitlines()
                  if line.startswith("#") and line[1:].partition("=")[0].strip() == "data"]
        require(len(values) == 1, f"expected one data version in {manifest.name}")
        tags.update(values)
    require(len(tags) == 1, "card manifests disagree on validation data version")
    tag = tags.pop()
    require(re.fullmatch(r"validation-data-v[0-9]+", tag), "invalid validation data tag")
    pins = json.loads(read_metadata(harness / "validation-data.json"))
    require(isinstance(pins, dict) and tag in pins, "selected validation data pin is missing")
    pin = pins[tag]
    require(isinstance(pin, dict) and pin.get("asset") == tag + ".zip"
            and re.fullmatch(r"[0-9a-f]{64}", str(pin.get("sha256", "")))
            and type(pin.get("bytes")) is int and 0 < pin["bytes"] <= 2 * 1024**3,
            "invalid validation data pin")
    return tag, pin


def verify(archive, pin):
    require(archive.is_file() and not archive.is_symlink(), "validation archive is missing or linked")
    require(archive.stat().st_size == pin["bytes"] and digest(archive) == pin["sha256"],
            "validation archive differs from selected terminal pin; refusing to replace or use it")


@contextmanager
def locked(path, timeout=900):
    require(not path.is_symlink(), "linked validation cache lock")
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        end = time.monotonic() + timeout
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                require(time.monotonic() < end, "timed out waiting for validation archive cache")
                time.sleep(0.1)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class AssetRedirect(urllib.request.HTTPRedirectHandler):
    """Signed storage redirects must never receive the repository credential."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(urllib.parse.urlsplit(newurl).scheme == "https", "insecure release asset redirect")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.remove_header("Authorization")
        return redirected


def download_api(tag, pin, destination, token, repository=REPOSITORY, subject="validation release", hint=TOKEN_HINT, anonymous=False):
    """Download release `tag`'s asset `pin["asset"]` (exactly `pin["bytes"]` bytes) of `repository` into `destination`, with the token kept off the storage redirect. The compliance
    nightly calls this too, for its yardstick asset, with its own repository, subject and hint. The caller checks the digest. Explicit anonymous mode sends no credential, even when a token is supplied."""
    opener = urllib.request.build_opener(AssetRedirect())
    base = "https://api.github.com/repos/" + repository
    require(type(anonymous) is bool, "anonymous selection must be boolean")
    headers = {"User-Agent": "modem-workspace-validation-data",
               "X-GitHub-Api-Version": "2022-11-28", "Accept": "application/vnd.github+json"}
    if not anonymous:
        require(bool(token), "private release download requires a token")
        headers["Authorization"] = "Bearer " + token
    deadline = time.monotonic() + 900
    try:
        request = urllib.request.Request(base + "/releases/tags/" + tag, headers=headers)
        with opener.open(request, timeout=60) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        require(len(raw) <= 4 * 1024 * 1024, "release metadata exceeds size limit")
        release = json.loads(raw)
        require(isinstance(release, dict) and isinstance(release.get("assets"), list),
                "invalid release metadata")
        assets = [asset for asset in release["assets"]
                  if isinstance(asset, dict) and asset.get("name") == pin["asset"]]
        require(len(assets) == 1 and assets[0].get("size") == pin["bytes"]
                and type(assets[0].get("id")) is int and assets[0]["id"] > 0,
                "release asset does not match selected pin")
        headers["Accept"] = "application/octet-stream"
        request = urllib.request.Request(base + "/releases/assets/" + str(assets[0]["id"]), headers=headers)
        with opener.open(request, timeout=60) as response, (destination / pin["asset"]).open("xb") as stream:
            total = 0
            while True:
                require(time.monotonic() < deadline, "release download timed out")
                block = response.read(min(1024 * 1024, pin["bytes"] - total + 1))
                if not block:
                    break
                total += len(block)
                require(total <= pin["bytes"], "release asset exceeds pinned size")
                stream.write(block)
        # acquire() checks the complete byte count and digest before publication.
    except urllib.error.HTTPError as error:
        raise ValueError(f"{subject} download failed (HTTP {error.code}); check {hint}") from None
    except (urllib.error.URLError, OSError) as error:
        # Exception text can contain the signed redirect URL; retain only its type.
        raise ValueError(f"{subject} download failed ({type(error).__name__})") from None


def download(tag, pin, destination, env):
    environment = os.environ if env is None else env
    token = environment.get("GH_TOKEN") or environment.get("GITHUB_TOKEN")
    if token:
        download_api(tag, pin, destination, token)
        return
    require(shutil.which("gh") is not None, "GitHub CLI gh is required to download validation data")
    result = subprocess.run(["gh", "release", "download", tag, "--repo", REPOSITORY,
                             "--pattern", pin["asset"], "--dir", str(destination)],
                            env=env, capture_output=True, text=True, timeout=900, check=False)
    # Do not echo credential-bearing CLI output into retained artifacts.
    require(result.returncode == 0,
            f"validation release download failed (exit {result.returncode}); check release availability and "
            "VALIDATION_DATA_READ_TOKEN with Contents: read on kg7hf/modem-terminal-full")


def acquire(harness, cache=CACHE, archive=None, env=None):
    tag, pin = selection(harness)
    if archive is not None:
        verify(archive, pin)
        return archive.resolve(), tag, pin
    require(not cache.is_symlink(), "linked validation archive cache")
    cache.mkdir(parents=True, exist_ok=True)
    key = tag + "-" + pin["sha256"]
    final = cache / (key + ".zip")
    with locked(cache / (key + ".lock")):
        if final.exists() or final.is_symlink():
            verify(final, pin)
            print(f"Reusing verified {tag} archive", file=sys.stderr)
        else:
            print(f"Downloading pinned {tag} archive", file=sys.stderr)
            with tempfile.TemporaryDirectory(prefix=key + ".partial-", dir=cache) as temporary:
                temporary = Path(temporary)
                download(tag, pin, temporary, env)
                source = temporary / pin["asset"]
                verify(source, pin)
                source.replace(final)
    return final.resolve(), tag, pin

if __name__ == "__main__":
    raise SystemExit("Use tools/publishing/test_data/manage.py to install public fixtures.")
