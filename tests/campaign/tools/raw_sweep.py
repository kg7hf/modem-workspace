#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The raw sweep (P33 step 3c): the live receiver over the hourly raw recordings, listing every
burst it acquires with its UTC, and cutting a clip for each one the live monitor did not catch.

Each raw file is <YYYYMMDDTHHMMSSZ>_raw.wav (rawrec: 48 kHz, mono, 16-bit, about an hour from
the UTC in its name, consecutive files overlapping by about a minute). m110_app_decode --receiver
live --json runs the product's live receive path over it as fast as the file reads (its clock
counts samples, not wall time) and writes one JSON record per burst with begin_sample and the end
block. A burst's UTC is the file's start plus begin_sample over the sample rate, corrected by
--clock-ppm when the recorder's clock error is known: POSITIVE ppm means the recorder's clock
runs FAST, so its samples span less UTC than the nominal rate says, and the UTC of a sample is
the stamp plus samples / (48000 x (1 + ppm x 1e-6)). The nominal rate alone drifts about 3.6 s
an hour at 1000 ppm, so the match window widens with the offset into the file by the clock's
uncertainty. A burst within the match window of a clip in the bank's clip folders counts as
caught; the others are "missed" and are cut as clips in the monitor's own format (10 s pre-roll,
2 s post-roll, 16-bit mono 48 kHz, <UTC>_<receiver>_<mode>.wav with a sidecar <stem>.json of
schema m110-raw-sweep/2) into --out.

A burst the live receiver ended on a loss of lock is still on the air (terminal issue #56), so
its clip runs on to the next burst's preamble less the pre-roll, or to --cap-seconds, whichever
comes first; the sidecar says so (tail_after_loss_of_lock, tail_seconds). A burst seen in two
overlapping files is listed once, the copy whose clip the file end did not cut preferred; a clip
the file end does cut is marked truncated_by_file_end. The bursts' octets are ciphertext and the
live records carry their count only. Nothing here is distributed; it reads and writes the local
bank only (--out inside a git work tree is refused). sweep.json is rewritten after every file, so
a long sweep is readable as it runs.

Stated limitations: a burst that straddles a file end is recovered whole only because the recorder
overlaps consecutive files by about a minute; a burst longer than the overlap that a file end cuts
stays truncated_by_file_end and gets a warning line. The dedupe is per run, not across runs. A
capture gap marks the whole burst not screened downstream (conservative), not the post-gap blocks
alone. The clock correction is one number for the whole file.

usage: raw_sweep.py <m110_app_decode> <raw_dir_or_file> --out DIR [--clips DIR ...] [--receiver ic9100-a]
       [--pre-roll 10] [--post-roll 2] [--cap-seconds 180] [--match-seconds 3] [--clock-ppm PPM]
       [--clock-uncertainty-ppm PPM] [--tune-log tune-log.csv]
exit 0 when every raw file was swept; 2 on a tool failure or a refused --out.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import subprocess
import sys
import wave
from pathlib import Path

BEST_FLAGS = ["--engine", "siso", "--timing-track", "--turbo-cir-smoothing", "0.5", "--turbo-cir-adaptive", "8", "--turbo-cir-noise-aware"]
SAMPLE_RATE = 48000
BLOCK_SAMPLES = 240
SCHEMA = "m110-raw-sweep/2"
STAMP = re.compile(r"(\d{8}T\d{6}Z)")
# The clock's uncertainty when none is given: the codec inputs read hundreds of ppm (P33 step 3a).
DEFAULT_CLOCK_UNCERTAINTY_PPM = 1000.0
KNOWN_CLOCK_UNCERTAINTY_PPM = 100.0


def inside_git_work_tree(directory: Path) -> bool:
    """Whether the directory (or the nearest existing parent) is inside a git work tree: the
    clips must never land where a commit could pick them up."""
    probe = directory
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        result = subprocess.run(["git", "-C", str(probe), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, check=False)
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def stamp_of(name: str) -> dt.datetime | None:
    m = STAMP.search(name)
    return dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc) if m else None


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"


def stem_of(t: dt.datetime) -> str:
    return t.strftime("%Y%m%dT%H%M%SZ")


def frequency_at(tune_log: Path | None, when: dt.datetime) -> float | None:
    if tune_log is None or not tune_log.exists():
        return None
    last = None
    with tune_log.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            try:
                t = dt.datetime.strptime(row["utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            except (KeyError, ValueError):
                continue
            if t <= when and row.get("mhz"):
                last = float(row["mhz"])
    return last


def live_records(app: Path, raw: Path, work: Path) -> list[dict]:
    json_path = work / (raw.stem + ".live.json")
    command = [str(app), str(raw)] + BEST_FLAGS + ["--receiver", "live", "--json", str(json_path)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode not in (0, 1) or not json_path.exists():
        raise RuntimeError(f"m110_app_decode on {raw.name} exited {result.returncode}: {result.stderr.strip()[:200]}")
    records = []
    for line in json_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("{"):
            records.append(json.loads(line))
    return records


def block_of(record: dict, *keys: str) -> int | None:
    """The first of the record's block fields that is set: the live JSON writes -1 for one it never reached."""
    for key in keys:
        value = record.get(key)
        if value is not None and int(value) >= 0:
            return int(value)
    return None


def raw_frames(raw: Path) -> int:
    with wave.open(str(raw), "rb") as src:
        return src.getnframes()


def check_raw_format(src: wave.Wave_read, raw: Path) -> None:
    if src.getsampwidth() != 2 or src.getnchannels() != 1 or src.getframerate() != SAMPLE_RATE:
        raise RuntimeError(f"{raw.name}: expected 16-bit mono {SAMPLE_RATE} Hz, found {src.getsampwidth() * 8}-bit {src.getnchannels()}-channel {src.getframerate()} Hz")


def cut_clip(raw: Path, first: int, last: int, out_wav: Path) -> None:
    """Writes raw frames [first, last) as the clip; the caller bounded them to the file."""
    with wave.open(str(raw), "rb") as src:
        check_raw_format(src, raw)
        src.setpos(first)
        data = src.readframes(last - first)
    with wave.open(str(out_wav), "wb") as dst:
        dst.setnchannels(1)
        dst.setsampwidth(2)
        dst.setframerate(SAMPLE_RATE)
        dst.writeframes(data)


def bank_clip_times(clip_dirs: list[Path]) -> list[tuple[dt.datetime, Path]]:
    times = []
    for d in clip_dirs:
        for side in d.glob("*.json"):
            try:
                doc = json.loads(side.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            detect = doc.get("burst", {}).get("preamble_detect_utc")
            if detect:
                t = dt.datetime.strptime(detect[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
                times.append((t, side))
    return times


CLOCK_CONVENTION = "positive ppm: the recorder's clock runs fast; utc = stamp + samples / (48000 x (1 + ppm x 1e-6))"


class Clock:
    """The raw file's sample clock against UTC: the stamp in the name, the nominal rate corrected by
    the known error in ppm (CLOCK_CONVENTION), and the match window that grows with the offset by
    the uncertainty."""

    def __init__(self, clock_ppm: float | None, uncertainty_ppm: float, match_seconds: float):
        self.known = clock_ppm is not None
        self.ppm = clock_ppm or 0.0
        self.uncertainty_ppm = uncertainty_ppm
        self.match_seconds = match_seconds

    @property
    def utc_source(self) -> str:
        return "file_stamp_clock_corrected" if self.known else "file_stamp"

    def seconds_of(self, samples: int) -> float:
        return samples / (SAMPLE_RATE * (1.0 + self.ppm * 1e-6))

    def utc_of(self, start: dt.datetime, samples: int) -> dt.datetime:
        return start + dt.timedelta(seconds=self.seconds_of(samples))

    def window_at(self, samples: int) -> float:
        return self.match_seconds + self.uncertainty_ppm * 1e-6 * self.seconds_of(samples)


def burst_rows(raw: Path, start: dt.datetime, records: list[dict], clock: Clock, a: argparse.Namespace, caught: list[tuple[dt.datetime, Path]], tune_log: Path | None) -> list[dict]:
    """One row per burst of the file: its UTC, its extent in the file (the tail after a loss of lock
    running to the next burst less the pre-roll or the cap), and whether the bank caught it."""
    total = raw_frames(raw)
    pre_roll = a.pre_roll * SAMPLE_RATE
    post_roll = a.post_roll * SAMPLE_RATE
    begins = sorted(int(record.get("begin_sample", 0)) for record in records)
    rows = []
    for record in records:
        begin = int(record.get("begin_sample", 0))
        end_block = block_of(record, "no_dcd_block", "dcd_block", "begin_block")
        end = max(begin, end_block * BLOCK_SAMPLES) if end_block is not None else begin
        when = clock.utc_of(start, begin)
        window = clock.window_at(begin)
        nearest = min((abs((when - t).total_seconds()) for t, _ in caught), default=None)
        missed = nearest is None or nearest > window
        tail = record.get("end_reason") == "loss_of_lock"
        clip_end = end + post_roll
        tail_end = None
        if tail:
            following = [b for b in begins if b > begin]
            cap_end = begin + a.cap_seconds * SAMPLE_RATE
            tail_end = min(following[0] - pre_roll, cap_end) if following else cap_end
            tail_end = max(tail_end, end)
            clip_end = tail_end + post_roll
        first = max(0, begin - pre_roll)
        last = min(total, clip_end)
        rows.append({"raw_file": raw.name, "begin_sample": begin, "end_sample": end, "utc": iso(when), "offset_seconds": round(clock.seconds_of(begin), 3), "match_window_seconds": round(window, 3),
                     "mode": record.get("mode"), "end_reason": record.get("end_reason"), "eom": record.get("eom"), "octets": record.get("octets"), "exact": record.get("exact"),
                     "nearest_bank_clip_seconds": nearest, "missed": missed, "frequency_mhz": frequency_at(tune_log, when), "clip_first": first, "clip_last": last,
                     "truncated_by_file_end": clip_end > total, "tail_after_loss_of_lock": tail, "tail_seconds": round((tail_end - end) / SAMPLE_RATE, 3) if tail else 0.0,
                     "record": record, "start_utc": start})
    return rows


def dedupe(listing: list[dict]) -> list[dict]:
    """A burst seen in two overlapping files is kept once: the copy the file end did not cut, else the first."""
    kept: list[dict] = []
    for row in listing:
        when = dt.datetime.strptime(row["utc"][:26], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=dt.timezone.utc)
        twin = None
        for other in kept:
            other_when = dt.datetime.strptime(other["utc"][:26], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=dt.timezone.utc)
            if other["raw_file"] != row["raw_file"] and abs((when - other_when).total_seconds()) <= max(row["match_window_seconds"], other["match_window_seconds"]):
                twin = other
                break
        if twin is None:
            kept.append(row)
        elif twin["truncated_by_file_end"] and not row["truncated_by_file_end"]:
            kept[kept.index(twin)] = row
            row["duplicate_of"] = twin["raw_file"]
        else:
            twin.setdefault("also_in", []).append(row["raw_file"])
    return kept


def write_clip(row: dict, raw_dir: Path, out: Path, a: argparse.Namespace, clock: Clock) -> None:
    record = row["record"]
    when = dt.datetime.strptime(row["utc"][:26], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=dt.timezone.utc)
    mode = str(record.get("mode", "unknown")).replace("/", "")
    stem = f"{stem_of(when - dt.timedelta(seconds=a.pre_roll))}_{a.receiver}_{mode}"
    clip = out / (stem + ".wav")
    first, last = row["clip_first"], row["clip_last"]
    cut_clip(raw_dir / row["raw_file"], first, last, clip)
    begin, end = row["begin_sample"], row["end_sample"]
    sidecar = {"schema": SCHEMA, "source": "raw-sweep", "raw_file": row["raw_file"],
               "clip": {"file": clip.name, "format": "pcm16", "sample_rate_hz": SAMPLE_RATE, "channels": 1, "start_utc": iso(clock.utc_of(row["start_utc"], first)),
                        "frames": last - first, "pre_roll_seconds": (begin - first) / SAMPLE_RATE, "post_roll_seconds": max(0, last - end) / SAMPLE_RATE - row["tail_seconds"],
                        "truncated_by_file_end": row["truncated_by_file_end"], "tail_after_loss_of_lock": row["tail_after_loss_of_lock"], "tail_seconds": row["tail_seconds"],
                        "utc_source": clock.utc_source, "clock_ppm_applied": a.clock_ppm or 0.0, "clock_convention": CLOCK_CONVENTION},
               "receiver": {"id": a.receiver},
               "burst": {"mode": record.get("mode"), "preamble_detect_utc": row["utc"], "end_reason": record.get("end_reason"), "eom_found": record.get("eom"), "blocks": record.get("blocks"),
                         "octets": record.get("octets")},
               "frequency_mhz": row["frequency_mhz"], "live_record": record}
    (out / (stem + ".json")).write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")
    row["clip"] = clip.name


def write_listing(out: Path, listing: list[dict], files_swept: int, files_total: int) -> None:
    public = [{k: v for k, v in row.items() if k not in ("record", "start_utc")} for row in listing]
    (out / "sweep.json").write_text(json.dumps({"schema": SCHEMA, "files_swept": files_swept, "files_total": files_total, "bursts": public}, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("app")
    ap.add_argument("raw")
    ap.add_argument("--out", required=True)
    ap.add_argument("--clips", nargs="*", default=[])
    ap.add_argument("--receiver", default="ic9100-a")
    ap.add_argument("--pre-roll", type=int, default=10)
    ap.add_argument("--post-roll", type=int, default=2)
    ap.add_argument("--cap-seconds", type=int, default=180)
    ap.add_argument("--match-seconds", type=float, default=3.0)
    ap.add_argument("--clock-ppm", type=float, default=None, help="the recorder's clock error in ppm, positive when its clock runs fast (" + CLOCK_CONVENTION + ")")
    ap.add_argument("--clock-uncertainty-ppm", type=float, default=None, help=f"how far the clock may be off ({DEFAULT_CLOCK_UNCERTAINTY_PPM:.0f} unknown, {KNOWN_CLOCK_UNCERTAINTY_PPM:.0f} with --clock-ppm)")
    ap.add_argument("--tune-log", default="")
    a = ap.parse_args()
    app = Path(a.app).resolve()
    raw_path = Path(a.raw)
    raws = sorted(raw_path.glob("*_raw.wav")) if raw_path.is_dir() else [raw_path]
    raw_dir = raw_path if raw_path.is_dir() else raw_path.parent
    out = Path(a.out)
    if inside_git_work_tree(out.resolve()):
        print(f"FAIL: --out {a.out} is inside a git work tree; the clips must not land where a commit could pick them up", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    tune_log = Path(a.tune_log) if a.tune_log else None
    uncertainty = a.clock_uncertainty_ppm if a.clock_uncertainty_ppm is not None else (KNOWN_CLOCK_UNCERTAINTY_PPM if a.clock_ppm is not None else DEFAULT_CLOCK_UNCERTAINTY_PPM)
    clock = Clock(a.clock_ppm, uncertainty, a.match_seconds)
    caught = bank_clip_times([Path(c) for c in a.clips])
    listing: list[dict] = []
    swept = 0
    for raw in raws:
        start = stamp_of(raw.name)
        if start is None:
            print(f"skip {raw.name}: no UTC stamp in the name", file=sys.stderr)
            continue
        try:
            records = live_records(app, raw, out)
            rows = burst_rows(raw, start, records, clock, a, caught, tune_log)
        except (RuntimeError, OSError, wave.Error) as error:
            print("FAIL:", error, file=sys.stderr)
            return 2
        listing = dedupe(listing + rows)
        swept += 1
        write_listing(out, listing, swept, len(raws))
    for row in listing:
        if row["truncated_by_file_end"] and "duplicate_of" not in row and "also_in" not in row:
            print(f"WARNING: {row['utc']} {row['raw_file']} is cut at the file end and no overlapping copy covers it (a burst longer than the recorder's overlap)", file=sys.stderr)
    try:
        for row in listing:
            if row["missed"] and "clip" not in row:
                write_clip(row, raw_dir, out, a, clock)
                tail = f" tail={row['tail_seconds']:.1f}s" if row["tail_after_loss_of_lock"] else ""
                print(f"{row['utc']} {row['raw_file']} begin={row['begin_sample']} end={row['end_sample']} mode={row['mode']} end_reason={row['end_reason']}{tail} MISSED -> {row['clip']}")
            elif "clip" not in row:
                print(f"{row['utc']} {row['raw_file']} begin={row['begin_sample']} end={row['end_sample']} mode={row['mode']} end_reason={row['end_reason']} caught")
    except (RuntimeError, OSError, wave.Error) as error:
        print("FAIL:", error, file=sys.stderr)
        write_listing(out, listing, swept, len(raws))
        return 2
    write_listing(out, listing, swept, len(raws))
    print(f"swept {swept} file(s): {len(listing)} burst(s), {sum(r['missed'] for r in listing)} missed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
