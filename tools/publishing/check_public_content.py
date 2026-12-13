#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker
"""Check staged public source and test inputs for restricted station identifiers.

This checks literal identifiers, not decoded or spoken audio. Opaque files require
an explicit content-hash review; an empty regex result cannot approve a recording.
Archives are never extracted to disk. A reviewed simple gzip-tar may be inspected
as a bounded stream to distinguish compressed coincidences from real member text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import zlib

IDENTIFIER = re.compile(r"(?<![A-Z0-9])(?:(?:AAR|AAD|AFA|AAT)[0-9][A-Z]{1,3}|1HF[ \t\r\n]{0,8}AAT)(?![A-Z0-9])", re.I | re.ASCII)
# Previously reviewed recording and archive withdrawn after decoded identity review.
# Exact-content rejection takes precedence over any retained approval record.
WITHDRAWN_SHA256 = frozenset((
    "943b6f6ef31ffc376347093baa33760dfaca66b628d87d2e2618c3974602d6e1",
    "b4e8d2201b6e6f8c5938d7efbefb9ebbec1a53c1382c6453d28c900014d7e945",
))
TEXT_SUFFIXES = frozenset(".c .cc .cpp .cxx .h .hh .hpp .hxx .s .ld .cmake .in .py .sh .ps1 .bat .cmd .md .rst .txt .json .jsonl .yaml .yml .toml .ini .cfg .conf .csv .tsv .xml .html .css .js .ts .svg .scn .gdb .pl .patch .code-workspace .gitignore .gitattributes .gitmodules .clang-format .clang-tidy".split())
# Bound retained text without excluding ordinary generated device headers.
TEXT_LIMIT_BYTES = 4 * 1024 * 1024
LEGACY_SOURCE_SUFFIXES = frozenset(".c .cc .cpp .cxx .h .hh .hpp .hxx".split())
TEXT_NAMES = frozenset(("LICENSE", "COPYING", "NOTICE", "AUTHORS", "README", "Makefile", "Dockerfile", "CMakeLists.txt", "SHA256SUMS", "INDEX.sha256", "COPYRIGHT", ".gitignore", ".gitattributes", ".gitmodules", ".clang-format", ".clang-tidy", ".dockerignore", ".clang-format-ignore"))
METHODS = frozenset(("decoded-payload-reviewed", "generated-payload-reviewed", "audio-reviewed", "image-reviewed", "archive-members-reviewed", "binary-content-reviewed"))


def internal_document_path(path) -> bool:
    """Keep private AI documentation out of public trees and inspected archives."""
    parts = str(path).replace("\\", "/").casefold().split("/")
    return any(left == "docs" and right == "ai" for left, right in zip(parts, parts[1:]))


def redact(text: str) -> str:
    """Avoid repeating a rejected identifier in console output or a PR receipt."""
    return IDENTIFIER.sub("[restricted-station]", text)


def load_reviews(path: Path | None) -> dict:
    """Read concise human review notes keyed by exact file content, never by name."""
    if path is None:
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("review file must contain a list")
    result = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"sha256", "method", "note"}
                or not isinstance(row["sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is None
                or row["method"] not in METHODS
                or not isinstance(row["note"], str) or not row["note"].strip()
                or row["sha256"] in result):
            raise ValueError("invalid or duplicate content review")
        result[row["sha256"]] = row
    return result


def byte_patterns():
    """Use byte offsets for UTF-16 too; surrogate pairs cannot shift a boundary."""
    patterns = [re.compile(IDENTIFIER.pattern.encode("ascii"), re.I | re.ASCII)]
    for encoding, unit in (("utf-16-le", b"[A-Z0-9]\x00"), ("utf-16-be", b"\x00[A-Z0-9]")):
        prefixes = b"|".join(prefix.encode(encoding) for prefix in ("AAR", "AAD", "AFA", "AAT"))
        digit = b"[0-9]\x00" if encoding.endswith("le") else b"\x00[0-9]"
        letter = b"[A-Z]\x00" if encoding.endswith("le") else b"\x00[A-Z]"
        space = b"[ \t\r\n]\x00" if encoding.endswith("le") else b"\x00[ \t\r\n]"
        station = b"(?:" + prefixes + b")" + digit + b"(?:" + letter + b"){1,3}"
        encoded = "1HF".encode(encoding) + b"(?:" + space + b"){0,8}" + "AAT".encode(encoding)
        patterns.append(re.compile(b"(?<!" + unit + b")(?:(?:" + station + b")|(?:" + encoded
                                   + b"))(?!" + unit + b")", re.I | re.ASCII))
    return patterns


BYTE_PATTERNS = byte_patterns()


def literal_matches(raw: bytes, final: bool = True, first: int = 0) -> int:
    """Count eligible starts; retain enough context on both sides of each chunk."""
    cutoff = len(raw) if final else max(0, len(raw) - 32)
    return sum(first <= match.start() < cutoff for pattern in BYTE_PATTERNS for match in pattern.finditer(raw))


def read_stream(stream, maximum_bytes: int):
    """Stream large recordings/archives with bounded buffers; retain only small text."""
    digest = hashlib.sha256()
    tail = b""
    prefix = bytearray()
    total = hits = first = 0
    while True:
        block = stream.read(64 * 1024)
        if not block:
            break
        total += len(block)
        if total > maximum_bytes:
            raise ValueError("file exceeds selected scan size limit")
        digest.update(block)
        if len(prefix) < TEXT_LIMIT_BYTES:
            prefix.extend(block[:TEXT_LIMIT_BYTES - len(prefix)])
        window = tail + block
        hits += literal_matches(window, final=False, first=first)
        cutoff = max(0, len(window) - 32)
        carry_start = max(0, cutoff - 2)
        tail = window[carry_start:]
        first = cutoff - carry_start
    hits += literal_matches(tail, first=first)
    return bytes(prefix), total <= len(prefix), digest.hexdigest(), hits


def read_content(path: Path, maximum_bytes: int):
    """Read a file through the same bounded literal/hash scanner used for members."""
    with path.open("rb") as stream:
        return read_stream(stream, maximum_bytes)


def is_text(path: Path, raw: bytes) -> bool:
    """Only known source/document formats qualify for literal-only review."""
    if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in TEXT_NAMES:
        return False
    if raw.startswith((b"PK\x03\x04", b"\x1f\x8b", b"RIFF", b"RIFX", b"RF64", b"fLaC", b"OggS", b"ID3", b"FORM")):
        return False
    try:
        text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except UnicodeError:
        # Legacy vendor C/C++ comments may use Windows punctuation. Keep this
        # fallback out of arbitrary text/binary formats and malformed UTF-16.
        if path.suffix.lower() not in LEGACY_SOURCE_SUFFIXES or raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return False
        try:
            text = raw.decode("cp1252", errors="strict")
        except UnicodeError:
            return False
    return all(ord(char) >= 32 or char in "\n\r\t\f" for char in text)


def is_link(path: Path) -> bool:
    """Reject Windows junction/reparse entries as well as ordinary symbolic links."""
    try:
        return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def inspect_file(path: Path, reviews: dict, maximum_bytes: int) -> dict:
    """Return a redacted result; real uncompressed literal hits remain rejected."""
    result = {"path": redact(str(path)), "status": "blocked"}
    if internal_document_path(path):
        return dict(result, status="rejected", reason="private docs/AI path")
    if is_link(path) or not path.is_file():
        return dict(result, reason="not a regular unlinked file")
    if IDENTIFIER.search(str(path)):
        return dict(result, status="rejected", reason="restricted identifier in path")
    try:
        raw, complete, digest, hits = read_content(path, maximum_bytes)
    except OSError:
        return dict(result, reason="cannot read file")
    except ValueError:
        return dict(result, reason="file exceeds selected scan size limit")
    if digest in WITHDRAWN_SHA256:
        return dict(result, status="rejected", reason="withdrawn restricted recording or archive")
    review = reviews.get(digest)
    if (raw.startswith(b"\x1f\x8b") and review is not None
            and review["method"] == "archive-members-reviewed"):
        return inspect_reviewed_tar(path, reviews, maximum_bytes, digest, hits)
    return classify_content(path, reviews, raw, complete, digest, hits)


def classify_content(path, reviews, raw, complete, digest, hits):
    """Apply the same literal and per-content review rules inside and outside archives."""
    result = {"path": redact(str(path)), "status": "blocked"}
    if digest in WITHDRAWN_SHA256:
        return dict(result, status="rejected", reason="withdrawn restricted recording or archive")
    if internal_document_path(path):
        return dict(result, status="rejected", reason="private docs/AI path")
    if hits:
        return dict(result, status="rejected", reason="restricted-form literal bytes; opaque content needs triage", matches=hits)
    if complete and is_text(path, raw):
        return dict(result, status="text-clear")
    review = reviews.get(digest)
    if review is None:
        return dict(result, reason="opaque content needs payload/member review", sha256=digest)
    archive = path.name.lower().endswith((".zip", ".tar", ".gz", ".xz", ".bz2", ".7z")) or raw.startswith((b"PK\x03\x04", b"\x1f\x8b"))
    if archive and review["method"] != "archive-members-reviewed":
        return dict(result, reason="archive needs review of every member", sha256=digest)
    audio = (path.suffix.lower() in (".wav", ".raw", ".pcm", ".mp3", ".flac", ".ogg", ".aif", ".aiff", ".m4a", ".aac")
             or raw.startswith((b"RIFF", b"RIFX", b"RF64", b"fLaC", b"OggS", b"ID3"))
             or raw.startswith(b"FORM") and raw[8:12] in (b"AIFF", b"AIFC"))
    if audio and review["method"] not in (
            "decoded-payload-reviewed", "generated-payload-reviewed", "audio-reviewed"):
        return dict(result, reason="recording needs decoded, generated or audible payload review", sha256=digest)
    return dict(result, status="content-reviewed", sha256=digest, method=review["method"])


class RestrictedArchiveText(ValueError):
    """Literal text found in a container header, including ignored field tails."""


def simple_tar_header(buffer):
    """Validate raw bytes before parsing; do not depend on tarfile's internal hooks."""
    if len(buffer) != 512:
        raise ValueError("truncated USTAR header")
    if literal_matches(buffer):
        raise RestrictedArchiveText("restricted identifier in raw archive header")
    if not any(buffer):
        return None
    if buffer[257:263] != b"ustar\x00" or buffer[156:157] not in (b"0", b"\x00"):
        raise ValueError("only simple regular USTAR members are supported")
    return tarfile.TarInfo.frombuf(buffer, "utf-8", "surrogateescape")


class TarMemberStream:
    """Expose exactly one declared regular member, leaving alignment bytes unread."""
    def __init__(self, stream, size):
        self.stream, self.remaining = stream, size

    def read(self, size):
        count = min(size, self.remaining)
        block = self.stream.read(count)
        if len(block) != count:
            raise ValueError("truncated USTAR member")
        self.remaining -= count
        return block


class GzipTarStream:
    """Read one gzip member, with a bounded output and no ignored concatenated tail."""
    def __init__(self, source):
        self.source = source
        self.decoder = zlib.decompressobj(31)
        self.pending = b""
        self.expanded = 0
        self.done = False

    def read(self, size):
        output = bytearray()
        while len(output) < size and not self.done:
            if not self.pending:
                self.pending = self.source.read(65536)
                if not self.pending:
                    raise ValueError("truncated gzip stream")
            block = self.decoder.decompress(self.pending, size - len(output))
            self.pending = self.decoder.unconsumed_tail
            self.expanded += len(block)
            if self.expanded > 8 * 1024**3:
                raise ValueError("archive expanded size exceeds limit")
            output.extend(block)
            if self.decoder.eof:
                if self.decoder.unused_data or self.pending or self.source.read(1):
                    raise ValueError("trailing or concatenated gzip content")
                self.done = True
        return bytes(output)


def inspect_reviewed_tar(path, reviews, maximum_bytes, digest, compressed_hits):
    """Narrow fallback for reviewed simple USTAR inputs; no archive approval inheritance."""
    result = {"path": redact(str(path)), "status": "blocked", "sha256": digest}
    try:
        with path.open("rb") as source:
            header = source.read(10)
            if len(header) != 10 or header[:4] != b"\x1f\x8b\x08\x00":
                raise ValueError("reviewed gzip-tar requires an unadorned gzip header")
            source.seek(0)
            stream = GzipTarStream(source)
            seen, expanded = set(), 0
            while True:
                member = simple_tar_header(stream.read(512))
                if member is None:
                    padding = 0
                    while True:
                        block = stream.read(65536)
                        if not block:
                            break
                        padding += len(block)
                        if any(block) or padding > 10240:
                            raise ValueError("nonzero or excessive trailing tar data")
                    if padding < 512 or not seen:
                        raise ValueError("missing USTAR ending or empty archive")
                    break
                name = member.name
                parts = name.split("/")
                if (not name or name.startswith("/") or "\\" in name or ":" in name
                        or any(part in ("", ".", "..") for part in parts)
                        or name.casefold() in seen or len(seen) >= 10000
                        or not member.isfile() or member.issparse() or member.pax_headers
                        or member.size < 0 or member.size > maximum_bytes):
                    raise ValueError("unsupported or unsafe gzip-tar member")
                seen.add(name.casefold())
                expanded += member.size
                if expanded > 8 * 1024**3:
                    raise ValueError("archive expanded size exceeds limit")
                metadata = "\n".join((name, member.linkname, member.uname, member.gname))
                if IDENTIFIER.search(metadata):
                    return dict(result, status="rejected", reason="restricted identifier in archive metadata")
                raw, complete, member_digest, hits = read_stream(TarMemberStream(stream, member.size), maximum_bytes)
                padding_size = (-member.size) % 512
                padding_bytes = stream.read(padding_size)
                if len(padding_bytes) != padding_size or any(padding_bytes):
                    raise ValueError("nonzero or truncated member alignment padding")
                lower = name.lower()
                if lower.endswith((".zip", ".tar", ".gz", ".xz", ".bz2", ".7z")) or raw.startswith((b"PK\x03\x04", b"\x1f\x8b")):
                    raise ValueError("nested archives are unsupported")
                checked = classify_content(Path(name), reviews, raw, complete, member_digest, hits)
                if checked["status"] in ("blocked", "rejected"):
                    return dict(result, status=checked["status"], reason="archive member: " + checked["reason"], member=redact(name))
        return dict(result, status="content-reviewed", method="archive-members-reviewed",
                    compressed_literal_matches=compressed_hits, members_checked=len(seen))
    except RestrictedArchiveText:
        return dict(result, status="rejected", reason="restricted identifier in raw archive header")
    except (OSError, ValueError, tarfile.TarError, zlib.error, EOFError):
        return dict(result, reason="reviewed gzip-tar needs supported bounded member inspection")


def scan(roots: list[Path], reviews: dict, maximum_bytes: int) -> list[dict]:
    """Inspect supplied staging roots without following links or scanning Git metadata."""
    results = []
    for root in roots:
        if internal_document_path(root):
            results.append({"path": redact(str(root)), "status": "rejected", "reason": "private docs/AI path"})
            continue
        if is_link(root) or not root.is_dir():
            results.append(inspect_file(root, reviews, maximum_bytes))
            continue
        def failed_walk(error):
            results.append({"path": redact(str(error.filename)), "status": "blocked", "reason": "cannot enumerate directory"})
        for directory, names, files in os.walk(root, followlinks=False, onerror=failed_walk):
            for name in sorted(names[:]):
                child = Path(directory) / name
                if name == ".git":
                    names.remove(name)
                elif internal_document_path(child):
                    results.append({"path": redact(str(child)), "status": "rejected", "reason": "private docs/AI path"})
                    names.remove(name)
                elif is_link(child):
                    results.append(inspect_file(child, reviews, maximum_bytes))
                    names.remove(name)
                elif IDENTIFIER.search(str(child)):
                    results.append({"path": redact(str(child)), "status": "rejected", "reason": "restricted identifier in directory"})
            for name in sorted(files):
                if name != ".git":
                    results.append(inspect_file(Path(directory) / name, reviews, maximum_bytes))
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument("--reviews", type=Path, help="JSON list of exact sha256, method, note records")
    parser.add_argument("--max-file-mib", type=int, default=2048)
    args = parser.parse_args(argv)
    if not 1 <= args.max_file_mib <= 2048:
        parser.error("--max-file-mib must be between 1 and 2048")
    try:
        reviews = load_reviews(args.reviews)
    except (OSError, ValueError, TypeError):
        print("Invalid or unreadable content-review file.", file=sys.stderr)
        return 2
    rows = scan(args.roots, reviews, args.max_file_mib * 1024 * 1024)
    counts = {status: sum(row["status"] == status for row in rows) for status in ("text-clear", "content-reviewed", "rejected", "blocked")}
    print(json.dumps({"counts": counts, "findings": [row for row in rows if row["status"] in ("rejected", "blocked")],
                      "scope": "literal source/metadata checks plus supplied human content reviews; no signal decoding or Git-history audit"}, indent=2))
    return 1 if counts["rejected"] else 2 if counts["blocked"] or not rows else 0


if __name__ == "__main__":
    raise SystemExit(main())
