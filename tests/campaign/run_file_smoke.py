#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Terminal file-source smoke with a mock capture cut: what does each terminal build do with a burst whose audio has a hole?

For every case of a spec and every terminal build it starts one modem_terminal_host (input_device=file:, M110_MOCK_AUDIO_FILE and the mock-cut variables CUT_AT_FRAME / CUT_FRAMES /
REPORT_FRAMES), connects the control and data ports like a passive DTE client, scores the delivered bytes against the payload and records what the host's gap repair said:
repaired (a candidate fill was accepted), rejected (the repair was withheld), no_relock (the live receiver ended without EOM after the stall and no repair was asked for), no_gap_logged.
A burst that stalled is not settled when the signal ends: the host runs its post-decode search afterwards, so the runner waits for the host's closing line.
Real-time paced (the file source is a precision-timer source below the sound path) and Windows only. Several hosts run side by side (--parallel); the result does not depend on it.

usage: run_file_smoke.py --spec gap-specs/gap-smoke-next-burst.json --out RUNDIR [--build ID=HOST_EXE ...] [--parallel 3] [--base-port 21000]
Environment: CAMPAIGN_INPUTS (stored renders and payloads, see inputs_dir), CAMPAIGN_EXTRA_PATH (PATH prefix with the host's runtime DLLs, e.g. the WinLibs bin directory).
The spec's builds ({id, host_exe}) can be replaced or extended with --build, so a new terminal build is one more column of the same named set.
Exit: 0 every host ran to a verdict (record-only), 1 a run errored, 2 setup error (spec, missing or mismatching input, missing host exe, not Windows).
Writes in OUTDIR: hosts/<case>.<build>.log, cases.jsonl (one line per case x build as it finishes), summary.json (schema file-source-smoke.summary/1), summary.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

from lib import hoststop, inputs, messages  # noqa: E402

SCHEMA = "file-source-smoke.summary/1"
SPEC_SCHEMA = "campaign.file-smoke.spec/1"
POST_DECODE_DONE = re.compile(r"post-decode timing (selected|validation failed)|no repaired payload|repaired payload queued")
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
CONF = """position_id=M110-SMOKE-{key}
advertised_address=127.0.0.1
control_port={cp}
data_port={dp}
advertisement_interval_ms=5000
discovery_enabled=false
protocol_loopback=false
receive_only=true
input_device=file:
receive_level_percent=100
data_rate={rate}
receive_engine=turbo
idle_keepalive_ms=0
"""


byte_errors = messages.byte_errors


def classify(gap_lines: list[str]) -> str:
    text = " | ".join(gap_lines)
    if not gap_lines:
        return "no_gap_logged"
    if "STW_LATE" in text:
        return "late_withheld"          # a repair finished after the next burst's DCD was out: its octets are withheld
    if "began before" in text:
        return "next_burst_began"       # the next burst began while the repair was still waiting for the end: the repair is skipped
    if "STW_GAP candidate fill=" in text:
        return "repaired"
    if "no end found" in text:
        return "no_end_found"      # the no-relock watch gave up without seeing the transmission end
    if "no relock" in text:
        return "no_relock"
    if "candidate rejected" in text or "validation failed" in text or "withheld" in text:
        return "rejected"
    if "ended without EOM after a PC audio stall" in text:
        return "no_relock"   # the live receiver did not relock after the cut and no repair was asked for
    return "other"


def gap_lines_of(text: str) -> list[str]:
    return [line[:260] for line in text.splitlines() if line.startswith("STW_GAP") or "capture stall" in line or "PC audio" in line or "post-decode timing" in line
            or "transmission ended" in line or "no end found" in line or line.startswith("STW_LATE") or ("STW_DIAG" in line and re.search(r"late_octets=[1-9]", line)) or "began before" in line]


def watch_details(text: str) -> dict:
    """What the no-relock watch reported: the release time (STW_END t=, host stream clock), the seconds from the release to the detected end, and a give-up."""
    release = re.search(r"STW_END t=(\d+) ms.*eom=0", text)
    ended = re.search(r"the transmission ended ([\d.]+) s after the release", text)
    capture_to = re.search(r"repairing the whole burst, the capture to ([\d.]+) s", text)
    levels = re.search(r"watching for the transmission's end \(line ([^,]+), burst ([\d.e+-]+), threshold ([\d.e+-]+)\)", text)
    return {"release_ms": int(release.group(1)) if release else None, "end_after_release_s": float(ended.group(1)) if ended else None,
            "no_end_found": "no end found" in text, "watching": "watching for the transmission" in text,
            "capture_to_s": float(capture_to.group(1)) if capture_to else None,
            "line": levels.group(1) if levels else None, "burst": float(levels.group(2)) if levels else None, "threshold": float(levels.group(3)) if levels else None}


class PortPool:
    """Hands out free, unclaimed pairs of consecutive TCP ports from a base upward. A pair that cannot be bound is skipped: Windows reserves ranges of ports (Hyper-V, WinNAT; see
    `netsh int ipv4 show excludedportrange protocol=tcp`) and they move, so a fixed base that worked yesterday can make every host fail to start today."""

    def __init__(self, base: int, tries: int = 400) -> None:
        self.next_port, self.limit, self.claimed, self.lock = base, base + tries * 2, set(), threading.Lock()

    @staticmethod
    def bindable(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                return False
        return True

    def acquire(self) -> tuple[int, int]:
        with self.lock:
            while self.next_port < self.limit:
                control, data = self.next_port, self.next_port + 1
                self.next_port += 2
                if control not in self.claimed and self.bindable(control) and self.bindable(data):
                    self.claimed.add(control)
                    return control, data
        raise RuntimeError("no free port pair above the base port")

    def release(self, control: int) -> None:
        with self.lock:
            self.claimed.discard(control)


DIAG_FIELDS = ("command_drops", "octet_drops", "late_octets", "hold_timeouts", "dte_busy")


def parse_diag(text: str) -> dict | None:
    """The host's last STW_DIAG line (printed when it stops gracefully, or every few minutes) as numbers."""
    lines = [line for line in text.splitlines() if line.startswith("STW_DIAG")]
    if not lines:
        return None
    return {name: int(match.group(1)) for name in DIAG_FIELDS if (match := re.search(rf"\b{name}=(\d+)", lines[-1]))}


def run_case(args, slot: int, case: dict, build: dict, spec: dict, out: Path) -> dict:
    cp, dp = args.ports.acquire()
    key = f"{case['id']}.{build['id']}"
    tmp = Path(tempfile.mkdtemp(prefix=f"fss{cp}_", dir=args.tmp))
    (tmp / "host.conf").write_text(CONF.format(key=f"{cp:05d}", cp=cp, dp=dp, rate=case["rate"]), encoding="ascii")
    env = inputs.child_environment(M110_MOCK_AUDIO_FILE=case["wav_path"])
    for variable in [name for name in env if name.startswith("M110_MOCK_AUDIO_") and name != "M110_MOCK_AUDIO_FILE"]:
        del env[variable]
    if case.get("cut_frames"):
        env.update(M110_MOCK_AUDIO_CUT_AT_FRAME=str(case["cut_at"]), M110_MOCK_AUDIO_CUT_FRAMES=str(case["cut_frames"]), M110_MOCK_AUDIO_REPORT_FRAMES=str(case["report_frames"]))
    host_log = out / "hosts" / f"{key}.log"
    log = host_log.open("w", encoding="utf-8")
    host = subprocess.Popen([build["host_exe"], "--config", str(tmp / "host.conf")], stdout=log, stderr=subprocess.STDOUT, env=env, creationflags=ABOVE_NORMAL_PRIORITY_CLASS | hoststop.CREATE_NO_WINDOW)
    row = {"case": case["id"], "build": build["id"], "rate": case["rate"], "wav_sha256": case.get("wav_sha256"), "ports": [cp, dp]}
    sockets: dict = {}
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            time.sleep(0.3)
            if "MODEM READY" in host_log.read_text(encoding="utf-8", errors="replace"):
                break
        else:
            failure = next((line for line in host_log.read_text(encoding="utf-8", errors="replace").splitlines() if "start failed" in line), "")
            raise RuntimeError("host never became ready" + (f": {failure}" if failure else ""))
        for role, port in (("control", cp), ("data", dp)):
            client = socket.create_connection(("127.0.0.1", port), 10.0)
            client.setblocking(False)
            sockets[client] = role
        started = time.monotonic()
        limit = started + float(case["seconds"]) + args.slack
        data = bytearray()
        pending = bytearray()
        status: list = []
        events: list = []                  # (seconds, 'rx' | 'nodcd' | 'data', bytes or None): one clock for the control and the data port, scored per message when the case names them
        expected_messages = len(case.get("messages") or [])
        nodcd_count = 0
        seen_rx = False
        ended = None
        settled = None
        first_data = last_data = no_dcd = None
        last_size, last_change = 0, time.monotonic()
        while time.monotonic() < limit:
            if expected_messages > 1:
                # several bursts in one capture: settled when the capture has played out, every message has closed and every repair that started has reported (finished, withheld or late)
                text_now = host_log.read_text(encoding="utf-8", errors="replace")
                repairs = text_now.count("repairing the whole burst") + text_now.count("probe alignment candidate")
                closings = len(POST_DECODE_DONE.findall(text_now)) + len(re.findall(r"^STW_LATE", text_now, re.MULTILINE))
                if settled is None and time.monotonic() - started >= float(case["seconds"]) and nodcd_count >= expected_messages and closings >= repairs:
                    settled = time.monotonic()
                if settled is not None and time.monotonic() - settled > args.after:
                    break
            elif ended is not None:
                # after the burst the host may still repair a stall (post-decode search): wait for its closing line, not a fixed time
                text_now = host_log.read_text(encoding="utf-8", errors="replace")
                if len(text_now) != last_size:
                    last_size, last_change = len(text_now), time.monotonic()
                stalled = "capture stall" in text_now
                searching = any(marker in text_now for marker in ("probe alignment candidate", "searching the capture", "watching for the transmission", "repairing the whole burst"))
                if "no end found" in text_now and not POST_DECODE_DONE.search(text_now):
                    searching = False
                if settled is None and ((not stalled and time.monotonic() - ended > args.after) or POST_DECODE_DONE.search(text_now)
                                        or (stalled and not searching and time.monotonic() - last_change > args.quiet)):
                    settled = time.monotonic()
                if settled is not None and time.monotonic() - settled > args.after:
                    break
                if time.monotonic() - ended > args.post_wait:
                    break
            readable, _, _ = select.select(list(sockets), [], [], 0.2)
            readable.sort(key=lambda client: sockets[client] != "data")        # octets first: a repair's octets arrive just before the NO DCD that closes their message
            for client in readable:
                try:
                    chunk = client.recv(8192)
                except BlockingIOError:
                    continue
                if not chunk:
                    continue
                if sockets[client] == "data":
                    data.extend(chunk)
                    events.append((time.monotonic() - started, "data", chunk))
                    first_data = round(time.monotonic() - started, 2) if first_data is None else first_data
                    last_data = round(time.monotonic() - started, 2)
                    continue
                pending.extend(chunk)
                while b"\n" in pending:
                    index = pending.index(b"\n")
                    line = bytes(pending[:index]).rstrip(b"\r").decode("ascii", "replace")
                    del pending[: index + 1]
                    if line.startswith("STATUS:RX:"):
                        status.append((round(time.monotonic() - started, 2), line))
                        events.append((time.monotonic() - started, "nodcd" if "NO DCD" in line else "rx", None))
                        nodcd_count += "NO DCD" in line
                        if "NO DCD" in line and seen_rx:
                            ended = time.monotonic()
                            no_dcd = no_dcd if no_dcd is not None else round(ended - started, 2)
                        elif "NO DCD" not in line:
                            seen_rx = True
        got = bytes(data)
        if expected_messages:
            references = [Path(message["payload_path"]).read_bytes() for message in case["messages"]]
            windows, orphans = messages.assign_messages(events)
            scored = messages.score_messages(windows, references)
            for entry, message in zip(scored["messages"], case["messages"]):
                entry["id"] = message["id"]
            row.update({"messages": scored["messages"], "extra_windows": scored["extra_windows"], "orphan_bytes": len(orphans), "bytes": len(got),
                        "exact": all(entry["exact"] for entry in scored["messages"]) and not scored["extra_windows"] and not orphans,
                        "byte_errors": sum(entry["byte_errors"] for entry in scored["messages"])})
        else:
            want = Path(case["payload_path"]).read_bytes()
            row.update({"bytes": len(got), "exact": got == want, "byte_errors": byte_errors(got, want)})
        row.update({"seconds": round(time.monotonic() - started, 1), "status": status, "verdict_seen": ended is not None or nodcd_count >= expected_messages > 0,
                    "first_data_s": first_data, "last_data_s": last_data, "no_dcd_s": no_dcd})
    except Exception as error:  # noqa: BLE001
        row["error"] = repr(error)
    finally:
        for client in sockets:
            client.close()
        row["host_stop"] = hoststop.stop(host)      # Ctrl+C on the host's own console, so that it prints its closing STW_DIAG counters
        log.close()
        args.ports.release(cp)
    text = host_log.read_text(encoding="utf-8", errors="replace")
    row["diag"] = parse_diag(text)
    lines = gap_lines_of(text)
    row["gap"] = classify(lines)
    row["gap_lines"] = lines[:8]
    row["watch"] = watch_details(text)
    row["resolved"] = [int(x) for x in re.findall(r"resolved=(\d)", text)]
    return row


def summarize(rows: list[dict], spec: dict, spec_sha: str, builds: list[dict], args, started: datetime) -> tuple[dict, str]:
    errors = sum("error" in row for row in rows)
    summary = {"schema": SCHEMA, "name": spec["name"], "spec_sha256": spec_sha, "started_utc": started.isoformat(), "finished_utc": datetime.now(timezone.utc).isoformat(),
               "machine": platform.node(), "python": sys.version.split()[0], "cpus": os.cpu_count(), "parallel": args.parallel,
               "builds": {b["id"]: {"host_exe": b["host_exe"], "host_sha256": inputs.sha256_file(Path(b["host_exe"]))} for b in builds}, "cases": len(spec["cases"]), "run_errors": errors, "per_build": {}}
    lines = [f"# {spec['name']}", "", f"{len(spec['cases'])} cases x {len(builds)} builds; machine `{platform.node()}`, parallel {args.parallel}; spec sha256 `{spec_sha[:16]}`.", ""]
    ids = [b["id"] for b in builds]
    lines += ["| case | " + " | ".join(f"{i}: bytes/byte errors/gap" for i in ids) + " |", "|---|" + "---|" * len(ids)]
    by = {(r["case"], r["build"]): r for r in rows}
    for case in spec["cases"]:
        def cell(r: dict) -> str:
            if "error" in r:
                return "ERROR"
            if "messages" in r:      # per message: bytes/byte errors, then the gap class
                return " ".join(f"{m['id']} {m['bytes']}/{m['byte_errors']}" for m in r["messages"]) + f" ({r['gap']}" + (f", {r['extra_windows']} extra" if r["extra_windows"] else "") + ")"
            return f"{r['bytes']}/{r['byte_errors']}/{r['gap']}"
        lines.append(f"| {case['id']} | " + " | ".join(cell(by[(case['id'], i)]) for i in ids) + " |")
    for build in ids:
        mine = [r for r in rows if r["build"] == build and "error" not in r]
        counts: dict = {}
        for r in mine:
            counts[r["gap"]] = counts.get(r["gap"], 0) + 1
        delivered = sorted(r["byte_errors"] for r in mine if r["bytes"] > 0)
        diag_rows = [r for r in mine if r.get("diag")]
        stops: dict = {}
        for r in mine:
            stops[r.get("host_stop", "unknown")] = stops.get(r.get("host_stop", "unknown"), 0) + 1
        summary["per_build"][build] = {"runs": len(mine), "exact": sum(r["exact"] for r in mine), "delivered_bytes": len(delivered), "gap_classes": counts,
                                       "median_byte_errors_when_delivered": delivered[len(delivered) // 2] if delivered else None,
                                       "host_stop": stops, "diag_logged": len(diag_rows), "hold_timeouts_nonzero": [r["case"] for r in diag_rows if r["diag"].get("hold_timeouts")],
                                       "late_octets_nonzero": [r["case"] for r in diag_rows if r["diag"].get("late_octets")]}
        lines += ["", f"{build}: {len(mine)} runs; exact {summary['per_build'][build]['exact']}; delivered bytes {len(delivered)}; gap classes {counts}"]
    return summary, "\n".join(lines) + "\n"


def parse_builds(spec: dict, overrides: list[str]) -> list[dict]:
    builds = {b["id"]: {"id": b["id"], "host_exe": inputs.expand(b["host_exe"])} for b in spec.get("builds", [])}
    for item in overrides:
        build_id, _, path = item.partition("=")
        if not build_id or not path:
            raise inputs.InputError(f"--build expects ID=HOST_EXE, got {item!r}")
        builds[build_id] = {"id": build_id, "host_exe": inputs.expand(path)}
    if not builds:
        raise inputs.InputError("no terminal build: give the spec builds or --build ID=HOST_EXE")
    for build in builds.values():
        if not Path(build["host_exe"]).is_file():
            raise inputs.InputError(f"build {build['id']}: {build['host_exe']} does not exist")
    return list(builds.values())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--build", action="append", default=[], metavar="ID=HOST_EXE", help="add or replace a terminal build column (repeatable)")
    parser.add_argument("--only", action="append", default=[], metavar="ID", help="run only these case ids (repeatable), for a quick check")
    parser.add_argument("--only-build", action="append", default=[], metavar="ID", help="run only these build columns (repeatable), e.g. a new build against stored baselines")
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--base-port", type=int, default=21000)
    parser.add_argument("--slack", type=float, default=75.0, help="seconds past the file length to wait for the verdict (the turbo gap search runs after the burst)")
    parser.add_argument("--after", type=float, default=3.0, help="seconds to keep listening after the verdict is settled")
    parser.add_argument("--quiet", type=float, default=12.0, help="a stalled burst with no repair search under way is settled after this many seconds without host log output")
    parser.add_argument("--post-wait", type=float, default=120.0, help="longest wait for the post-decode gap repair after NO DCD")
    parser.add_argument("--tmp", default=tempfile.gettempdir())
    args = parser.parse_args(argv)
    args.ports = PortPool(args.base_port)
    if sys.version_info < (3, 10):
        print("Setup error: Python 3.10 or newer is required.", file=sys.stderr)
        return 2
    if os.name != "nt":
        print("Setup error: the file source is a Windows host feature.", file=sys.stderr)
        return 2
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        if spec.get("schema") != SPEC_SCHEMA:
            raise inputs.InputError(f"{args.spec}: schema must be {SPEC_SCHEMA}")
        spec_sha = hashlib.sha256(args.spec.read_bytes()).hexdigest()
        if args.only:
            spec["cases"] = [case for case in spec["cases"] if case["id"] in args.only]
            if len(spec["cases"]) != len(set(args.only)):
                raise inputs.InputError(f"--only names a case the spec does not have: {args.only}")
        builds = parse_builds(spec, args.build)
        if args.only_build:
            builds = [b for b in builds if b["id"] in args.only_build]
            if len(builds) != len(set(args.only_build)):
                raise inputs.InputError(f"--only-build names a build that is not defined: {args.only_build}")
        base = spec.get("inputs_dir", "$CAMPAIGN_INPUTS")
        cases = []
        for case in spec["cases"]:
            wav_path = str(inputs.stored_input(base, case["wav"], case.get("wav_sha256"), f"{case['id']} render"))
            if case.get("messages"):      # several bursts in one capture: every message carries its own reference payload
                cases.append(dict(case, wav_path=wav_path, messages=[dict(message, payload_path=str(inputs.stored_input(base, message["payload"]["path"], message["payload"].get("sha256"),
                                                                                                                         f"{case['id']} message {message['id']} payload"))) for message in case["messages"]]))
                continue
            payload = case.get("payload", spec.get("payload"))
            cases.append(dict(case, wav_path=wav_path, payload_path=str(inputs.stored_input(base, payload["path"], payload.get("sha256"), f"{case['id']} payload"))))
        if args.out.exists():
            raise inputs.InputError(f"{args.out} exists; evidence is never overwritten")
    except (inputs.InputError, OSError, KeyError, ValueError) as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    (args.out / "hosts").mkdir(parents=True)
    hoststop.enable_ctrl_c()      # hosts inherit this process's Ctrl+C handling and are stopped with Ctrl+C
    spec = dict(spec, cases=cases)
    jobs = [(case, build) for case in cases for build in builds]
    rows = []
    started = datetime.now(timezone.utc)
    with (args.out / "cases.jsonl").open("w", encoding="utf-8") as sink, ThreadPoolExecutor(max_workers=args.parallel) as pool:
        futures = [pool.submit(run_case, args, index, case, build, spec, args.out) for index, (case, build) in enumerate(jobs)]
        for future in futures:
            row = future.result()
            rows.append(row)
            sink.write(json.dumps(row) + "\n")
            sink.flush()
            print(f"{row['case']} {row['build']}: bytes={row.get('bytes')} byte_errors={row.get('byte_errors')} gap={row['gap']}" + (f" ERROR {row['error']}" if "error" in row else ""), flush=True)
    summary, text = summarize(rows, spec, spec_sha, builds, args, started)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (args.out / "summary.md").write_text(text, encoding="utf-8")
    print("\n".join(text.splitlines()[-3:]))
    return 1 if summary["run_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
