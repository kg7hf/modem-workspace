#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Accelerated offline replay of whole one-hour recordings; not live endurance."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import wave

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "tests/continuous/retained-hour-v1.json"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def catalog():
    value = json.loads(CATALOG.read_text())
    require(value["schema"] == "continuous-dwells.inputs/1", "unsupported continuous input catalog")
    limit = value["adaptive_max_bad_frames"]
    require(limit is None or type(limit) is int and 0 <= limit < 250, "invalid adaptive review limit")
    require(value["adaptive_review_above"] == 59, "unsupported adaptive review policy")
    return value


def select(value, cases):
    available = [f"{mode}:{engine}" for mode in cases for engine in ("adaptive", "siso")
                 if mode != "75L" or engine == "adaptive"]
    chosen = [] if value == "none" else available if value == "all" else value.split(",")
    require(len(set(chosen)) == len(chosen) and all(x in available for x in chosen),
            "continuous must be none, all, or unique mode:engine names: " + ",".join(available))
    return chosen


def requirements(name):
    mode, engine = name.split(":")
    # RUNBOOK free-memory gates plus 512 MiB headroom. One decoder per job.
    memory = 2048 if engine == "adaptive" else {"2400L": 5632, "1200L": 4608}.get(mode, 3584)
    estimate = 180 if engine == "adaptive" else {"2400L": 6000, "1200L": 3600, "600L": 2100}.get(mode, 1800)
    return memory, estimate




def pn11(length):
    # O.153 x^11+x^9+1, MSB-first; 2047 bytes span eight full bit periods.
    reg, block = 0x7ff, bytearray()
    for _ in range(2047):
        byte = 0
        for _ in range(8):
            byte = byte * 2 + (reg & 1)
            reg = ((reg << 1) | (((reg >> 10) ^ (reg >> 8)) & 1)) & 0x7ff
        block.append(byte)
    return (bytes(block) * ((length + 2046) // 2047))[:length]


def verify_inputs(directory, row):
    for name, expected in row["files"].items():
        path = directory / name
        require(name in ("capture.wav", "payload.bin") and not path.is_symlink(), "unsafe continuous input")
        require(path.stat().st_size == expected["bytes"] and sha(path) == expected["sha256"], f"changed continuous input: {name}")
    length = row["rate"] * 3600 // 8
    require(row["payload_seconds"] == 3600 and row["files"]["payload.bin"]["bytes"] == length,
            "continuous payload is not the complete hour")
    require((directory / "payload.bin").read_bytes() == pn11(length), "continuous payload is not PN11")
    with wave.open(str(directory / "capture.wav"), "rb") as f:
        actual = dict(frames=f.getnframes(), sample_rate=f.getframerate(), channels=f.getnchannels(), sample_width=f.getsampwidth())
        require(actual == row["pcm"] and actual["sample_rate"] == 48000 and actual["channels"] == 1 and actual["sample_width"] == 2,
                "continuous capture PCM identity differs")
        require(actual["frames"] >= 48000 * 3600, "continuous capture was shortened")


def extract(archive, row, cache, expected_hash=None):
    if expected_hash is not None:
        require(sha(archive) == expected_hash, "continuous archive hash mismatch")
    key = row["mode"] + "-" + row["files"]["capture.wav"]["sha256"]
    destination = cache / key
    require(not destination.is_symlink(), "continuous cache entry must not be a symlink")
    if destination.exists():
        verify_inputs(destination, row)
        return destination
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hour-", dir=cache) as temporary:
        stage = Path(temporary) / "inputs"
        stage.mkdir()
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            require(len(members) == 2 and {m.name for m in members} == set(row["files"]), "continuous archive inventory differs")
            for m in members:
                require(m.isfile() and m.size == row["files"][m.name]["bytes"], "unsafe continuous archive member")
                with tar.extractfile(m) as source, (stage / m.name).open("xb") as target:
                    shutil.copyfileobj(source, target)
        verify_inputs(stage, row)
        try:
            stage.rename(destination)
        except FileExistsError:
            verify_inputs(destination, row)
    return destination


def stage_inputs(source, output, modes):
    require(not output.resolve().is_relative_to(ROOT), "archives must remain outside the repository")
    output.mkdir(parents=True, exist_ok=False)
    data = catalog()
    for mode in modes:
        require(mode in data["cases"], "unknown retained mode")
        row = data["cases"][mode]
        originals = {"capture.wav": source / mode / "trial-out-48k.wav",
                     "payload.bin": source / mode / (mode.lower() + "-payload.bin")}
        for name, path in originals.items():
            require(sha(path) == row["files"][name]["sha256"], f"original differs: {mode}/{name}")
        # Deterministic archive metadata; originals are opened read-only.
        with (output / ("dwell-" + mode + ".tar.gz")).open("xb") as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0, compresslevel=1) as gz:
                with tarfile.open(fileobj=gz, mode="w") as tar:
                    for name, path in originals.items():
                        info = tarfile.TarInfo(name)
                        info.size, info.mode = path.stat().st_size, 0o644
                        with path.open("rb") as f:
                            tar.addfile(info, f)
        print(f"Staged unchanged {mode} hour", flush=True)


def poisson_upper95(k):
    """Same log-space Poisson inversion as the retained compliance pool.py."""
    if k == 0:
        return -math.log(0.05)
    lo, hi = float(k), float(k) + 10 * math.sqrt(k + 1) + 10
    def cdf(mu):
        term = total = -mu
        for i in range(1, k + 1):
            term += math.log(mu / i)
            a, b = max(total, term), min(total, term)
            total = a + math.log1p(math.exp(b - a))
        return math.exp(total)
    for _ in range(200):
        mid = (lo + hi) * 0.5
        if cdf(mid) > 0.05:
            lo = mid
        else:
            hi = mid
    return (lo + hi) * 0.5


def parse_log(path, expected, row, engine, exit_code, peak_mib, bad_limit):
    """Read final output, not a process exit-code or longest partial payload."""
    text = path.read_text(encoding="utf-8")
    def one(pattern):
        matches = re.findall(pattern, text, re.MULTILINE)
        require(len(matches) == 1, "missing or repeated decoder record: " + pattern)
        return matches[0]
    mode = one(r"^burst=\d+[^\n]*\bmode=(\S+)")
    payload_hex = one(r"^\s*payload_hex=([0-9a-fA-F]*)\s*$")
    received = bytes.fromhex(payload_hex)
    eom = one(r"^\s*eom=(found|not-found)\b[^\n]*$")
    used_engine = one(r"^\s*equalizer_engine=(\w+)\b[^\n]*$")
    stream = dict(re.findall(r"(\w+)=([^\s]+)", one(r"^stream_summary (.*)$")))
    burst = dict(re.findall(r"(\w+)=([^\s]+)", one(r"^\s*(stream_release=.*)$")))
    summary = dict(re.findall(r"(\w+)=([^\s]+)", one(r"^summary (.*)$")))
    compared = min(len(expected), len(received))
    errors = sum((a ^ b).bit_count() for a, b in zip(expected, received))
    bits = compared * 8
    bad = int(stream["max_bad_frames"])
    checks = {
        "decoder_completed": exit_code in (0, 1) and int(summary["decoded_bursts"]) == 1,
        "mode": mode == str(row["rate"]) + "/long",
        "engine": used_engine == engine,
        "complete_payload": len(received) == len(expected),
        "peak_memory_reported": peak_mib > 0,
        "audio_quality": summary["audio_quality"] == "pass",
    }
    if engine == "siso":
        checks["eom"] = eom == "found"
        checks["ber_at_most_1e-5"] = bits > 0 and errors * 100000 <= bits
    else:
        checks.update(loss_of_lock=int(stream["loss_of_lock"]) == 0,
                      all_stream_blocks=int(burst["stream_blocks"]) == row["expected_stream_blocks"],
                      all_stream_bytes=int(burst["stream_bytes"]) == len(expected),
                      backstop_not_reached=bad < 250)
        if bad_limit is not None:
            checks["max_bad_frames_review_limit"] = bad <= bad_limit
    status = "passed" if all(checks.values()) else "failed"
    if status == "passed" and engine == "adaptive" and bad_limit is None:
        status = "needs-review"
    warnings = ["max_bad_frames exceeds 59; review ride-through margin"] if engine == "adaptive" and bad > 59 else []
    return {"schema": "continuous-dwells.result/1", "status": status, "mode": row["mode"], "engine": engine,
            "seed": row["seed"], "payload_seconds": 3600, "execution_kind": "accelerated-offline-replay",
            "input_audio_seconds": row["pcm"]["frames"] / row["pcm"]["sample_rate"],
            "bit_errors": errors, "compared_bits": bits,
            "missing_bytes": len(expected) - compared, "extra_bytes": max(0, len(received) - len(expected)),
            "mode_ok": checks["mode"], "exact": received == expected, "eom": eom == "found",
            "ber": errors / bits if bits else None, "ber_informational": engine == "adaptive",
            "peak_memory_mib": peak_mib, "decoder_exit": exit_code, "checks": checks,
            "stream_summary": stream, "burst_summary": burst, "adaptive_max_bad_frames": bad_limit, "warnings": warnings,
            "review_reason": "RUNBOOK 'well below 250' has no approved numeric limit" if status == "needs-review" else None}


def pool(records):
    """Keep mode and engine separate; replays of the same seed add no confidence."""
    groups = {}
    for r in records:
        groups.setdefault(r["mode"] + ":" + r["engine"], []).append(r)
    pooled = {}
    for key, values in groups.items():
        require(len({r["seed"] for r in values}) == len(values), "duplicate continuous realization")
        acquired = [r for r in values if r["mode_ok"]]
        errors = sum(r["bit_errors"] for r in acquired)
        bits = sum(r["compared_bits"] for r in acquired)
        ber = errors / bits if bits else None
        bound = poisson_upper95(errors) / bits if bits else None
        verdict = "NO DATA" if not bits else "FAIL" if ber > 1e-5 else "PASS" if bound <= 1e-5 else "PASS (unresolved)"
        pooled[key] = dict(trials=len(values), conditional_bit_errors=errors, conditional_compared_bits=bits,
                           conditional_ber=ber, upper95_ber=bound, target_ber=1e-5, verdict=verdict,
                           informational=values[0]["engine"] == "adaptive",
                           missing_bytes_total=sum(r["missing_bytes"] for r in values))
    return {"by_mode_engine": pooled, "conformance_verdict": "not_run",
            "note": "Continuous realizations only; governed tuning and held-out pooled campaigns are not included."}


def memory_snapshot(group=Path("/sys/fs/cgroup"), meminfo=Path("/proc/meminfo")):
    """Estimate headroom without treating verified input file cache as live RAM.

    Both active and inactive clean filesystem pages can be reclaimed. Exclude
    shmem, mapped, dirty/writeback and unevictable pages conservatively; never
    credit anonymous memory, slab or swap. MemAvailable also bounds the estimate.
    These counters are a snapshot, not a reservation or an OOM guarantee.
    """
    def counters(name):
        values = dict(line.split() for line in (group / name).read_text().splitlines())
        result = {key: int(value) for key, value in values.items()}
        require(all(value >= 0 for value in result.values()), "invalid memory counters")
        return result

    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB$", meminfo.read_text(), re.MULTILINE)
    require(match is not None, "MemAvailable is missing")
    host = int(match[1]) * 1024
    limit_text = (group / "memory.max").read_text().strip()
    limit = None if limit_text == "max" else int(limit_text)
    current = int((group / "memory.current").read_text())
    require(current >= 0 and (limit is None or limit > 0), "invalid cgroup memory limit/usage")
    stat = counters("memory.stat")
    required = {"anon", "file", "shmem", "file_mapped", "file_dirty", "file_writeback",
                "active_file", "inactive_file", "unevictable"}
    require(required <= stat.keys(), "required cgroup memory.stat counters are missing")
    file_pages = max(0, min(stat["file"] - stat["shmem"], stat["active_file"] + stat["inactive_file"]))
    credit = max(0, min(current, file_pages - stat["file_mapped"] - stat["file_dirty"]
                        - stat["file_writeback"] - stat["unevictable"]))
    raw = host if limit is None else max(0, min(host, limit - current))
    available = host if limit is None else max(0, min(host, limit, limit - current + credit))
    snapshot = dict(timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    host_available_bytes=host, limit_bytes=limit, current_bytes=current,
                    stat=stat, events=counters("memory.events"), reclaimable_file_bytes=credit,
                    raw_available_mib=raw / 2**20, available_mib=available / 2**20)
    for name in ("memory.peak", "memory.swap.current", "memory.swap.max", "memory.pressure"):
        if (group / name).is_file():
            snapshot[name] = (group / name).read_text().strip()
    return snapshot


def memory_admission(required_mib, path):
    record = {"schema": "continuous-dwells.memory/1", "required_mib": required_mib,
              "policy": "clean-unmapped-file-cache-v1", "admitted": False}
    try:
        record["before"] = memory_snapshot()
        record["admitted"] = record["before"]["available_mib"] >= required_mib
    except (OSError, ValueError) as error:
        record["error"] = str(error)
        raise
    finally:
        save(path, record)
    snapshot = record["before"]
    print(f"Memory admission: {snapshot['available_mib']:.1f} MiB estimated, "
          f"{snapshot['raw_available_mib']:.1f} MiB before file-cache credit, "
          f"{required_mib} MiB required; {'admitted' if record['admitted'] else 'refused'}", flush=True)
    require(record["admitted"],
            f"insufficient currently available memory: {record['before']['available_mib']:.1f} MiB "
            f"estimated, {required_mib} MiB required; no decoder started (see memory.json)")
    return record


def execute(command, log, timeout, required_mib, env):
    require(sys.platform == "linux", "continuous execution uses the provisioned Linux containers")
    memory_path = log.with_name("memory.json")
    memory = memory_admission(required_mib, memory_path)
    started = time.monotonic()
    with log.open("w", encoding="utf-8") as stream:
        process = None
        try:
            process = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, env=env, start_new_session=True)
            while True:
                pid, status, usage = os.wait4(process.pid, os.WNOHANG)
                if pid:
                    process.returncode = os.waitstatus_to_exitcode(status)
                    return process.returncode, usage.ru_maxrss / 1024, time.monotonic() - started
                if time.monotonic() - started >= timeout:
                    raise TimeoutError("continuous decoder timed out; whole process group stopped")
                time.sleep(0.2)
        finally:
            primary_error = sys.exc_info()[1]
            if process is not None and process.returncode is None:
                os.killpg(process.pid, signal.SIGKILL)
                _, status, _ = os.wait4(process.pid, 0)
                process.returncode = os.waitstatus_to_exitcode(status)
            try:
                memory["after"] = memory_snapshot()
                before, after = memory["before"]["events"], memory["after"]["events"]
                memory["event_deltas"] = {key: value - before[key] for key, value in after.items() if key in before}
            except (OSError, ValueError) as error:
                memory["after_error"] = str(error)
            try:
                save(memory_path, memory)
            except OSError as error:
                if primary_error is not None:
                    raise primary_error from error
                raise




def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="retained compliance cont directory, read-only")
    parser.add_argument("--out", type=Path, required=True, help="new external directory for immutable archives")
    parser.add_argument("--modes", default="2400L,1200L,600L,300L,150L,75L")
    args = parser.parse_args()
    stage_inputs(args.source, args.out, args.modes.split(","))


if __name__ == "__main__":
    main()
