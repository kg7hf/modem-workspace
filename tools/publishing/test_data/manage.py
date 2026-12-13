#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Verify and install pinned public test inputs; never publish or run downloaded code."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile

CATALOG = Path(__file__).with_name("catalog.json")
MAX_FILE = 2 * 1024**3
MAX_TOTAL = 8 * 1024**3
# Reject old cached/custom pins as well as the removed default catalogue entry.
WITHDRAWN_SHA256 = frozenset((
    "943b6f6ef31ffc376347093baa33760dfaca66b628d87d2e2618c3974602d6e1",
    "b4e8d2201b6e6f8c5938d7efbefb9ebbec1a53c1382c6453d28c900014d7e945",
))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def linked(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def digest(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def safe_name(name):
    require(isinstance(name, str) and name and "\\" not in name and not any(ord(char) < 32 or char in '<>:"|?*' for char in name),
            "invalid package member name")
    parts = PurePosixPath(name).parts
    require(not name.startswith("/") and all(part not in ("", ".", "..") for part in name.split("/")),
            "unsafe package member name")
    require(all(not part.endswith((" ", ".")) and not re.fullmatch(
        r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part) for part in parts),
        "nonportable package member name")
    return name


def validate_pin(pin):
    require(isinstance(pin, dict) and pin.get("format") in ("zip", "tar.gz"), "unsupported package format")
    require(type(pin.get("published")) is bool, "published must be boolean")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", pin.get("repository", "")) is not None,
            "invalid public repository")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+", pin.get("tag", "")) is not None, "invalid release tag")
    safe_name(pin.get("asset"))
    require("/" not in pin["asset"], "asset must be a filename")
    files = pin.get("files")
    require(isinstance(files, dict) and 0 < len(files) <= 10000, "invalid package inventory")
    for item in [pin] + list(files.values()):
        require(isinstance(item, dict) and type(item.get("bytes")) is int and 0 <= item["bytes"] <= MAX_FILE
                and re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", "")) is not None, "invalid size or SHA-256")
        require(item["sha256"] not in WITHDRAWN_SHA256, "package contains withdrawn restricted content")
    names = [safe_name(name) for name in files]
    require(len({name.casefold() for name in names}) == len(names), "case-colliding package members")
    require(sum(item["bytes"] for item in files.values()) <= MAX_TOTAL, "package expands beyond limit")
    return pin


def catalogue(path=CATALOG):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    require(data.get("schema") == "public-test-data/1" and isinstance(data.get("packages"), dict),
            "unsupported fixture catalogue")
    for name, pin in data["packages"].items():
        require(re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) is not None, "invalid package ID")
        validate_pin(pin)
    return data["packages"]


def verify_file(path, pin):
    require(path.is_file() and not linked(path), "package input must be a regular unlinked file")
    require(path.stat().st_size == pin["bytes"] and digest(path) == pin["sha256"], "package input differs from pin")


def verify_tree(root, files):
    require(root.is_dir() and not linked(root), "installed inputs must be an unlinked directory")
    actual = set()
    def walk_error(error):
        raise error
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
        for name in dirs + names:
            require(not linked(Path(directory) / name), "linked entry in installed inputs")
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            require(relative in files, "unexpected installed input")
            verify_file(path, files[relative])
            actual.add(relative)
    require(actual == set(files), "installed input inventory differs")


def write_member(source, target, pin):
    value = hashlib.sha256()
    remaining = pin["bytes"]
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as output:
        while remaining:
            block = source.read(min(1024 * 1024, remaining))
            require(bool(block), "truncated package member")
            output.write(block)
            value.update(block)
            remaining -= len(block)
        require(source.read(1) == b"", "oversized package member")
    require(value.hexdigest() == pin["sha256"], "package member SHA-256 differs")


def unpack(archive, pin, stage):
    seen = set()
    files = pin["files"]
    def accept(name, size, regular):
        safe_name(name)
        require(name not in seen and name in files and regular, "unexpected, duplicate or nonregular member")
        require(size == files[name]["bytes"], "package member size differs")
        seen.add(name)
        return stage / name
    if pin["format"] == "zip":
        with zipfile.ZipFile(archive) as package:
            require(len(package.infolist()) == len(files), "archive member count differs")
            for info in package.infolist():
                mode = info.external_attr >> 16
                regular = not info.is_dir() and not info.flag_bits & 1 and (
                    stat.S_IFMT(mode) in (0, stat.S_IFREG))
                target = accept(info.filename, info.file_size, regular)
                with package.open(info) as source:
                    write_member(source, target, files[info.filename])
    else:
        with tarfile.open(archive, "r|gz") as package:
            for info in package:
                target = accept(info.name, info.size, info.isfile() and not info.issparse())
                with package.extractfile(info) as source:
                    write_member(source, target, files[info.name])
    require(seen == set(files), "archive inventory differs")


def install(archive, pin, output):
    validate_pin(pin)
    verify_file(archive, pin)
    require(not any(parent.exists() and linked(parent) for parent in [output] + list(output.parents)),
            "linked output location")
    if output.exists():
        verify_tree(output, pin["files"])
        return output
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".test-inputs-", dir=output.parent) as temporary:
        stage = Path(temporary) / "inputs"
        stage.mkdir()
        unpack(archive, pin, stage)
        verify_tree(stage, pin["files"])
        stage.rename(output)
    return output


def fetch(pin, cache):
    """Anonymous only. Prepared assets cannot silently fetch from a private redirect."""
    validate_pin(pin)
    require(pin["published"], "package is prepared, not published; supply --archive explicitly")
    require(not cache.exists() or not linked(cache), "linked archive cache")
    cache.mkdir(parents=True, exist_ok=True)
    final = cache / (pin["sha256"] + "-" + pin["asset"])
    if final.exists():
        verify_file(final, pin)
        return final
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci"))
    from fetch_battery_data import download_api
    with tempfile.TemporaryDirectory(prefix=".download-", dir=cache) as temporary:
        temporary = Path(temporary)
        download_api(pin["tag"], pin, temporary, "", repository=pin["repository"],
                     subject="public test input", hint="anonymous public release availability", anonymous=True)
        source = temporary / pin["asset"]
        verify_file(source, pin)
        source.replace(final)
    return final


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalogue", type=Path, default=CATALOG)
    parser.add_argument("--package", required=True)
    parser.add_argument("--archive", type=Path, help="explicit local archive, verified against the same pin")
    parser.add_argument("--cache", type=Path, default=Path("test-data-cache"))
    parser.add_argument("--output", type=Path, required=True, help="new or already verified extraction directory")
    args = parser.parse_args(argv)
    packages = catalogue(args.catalogue)
    require(args.package in packages, "unknown test package")
    pin = packages[args.package]
    archive = args.archive if args.archive is not None else fetch(pin, args.cache)
    result = install(archive, pin, args.output)
    print(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, tarfile.TarError) as error:
        print(f"test inputs: {error}", file=sys.stderr)
        raise SystemExit(2)
