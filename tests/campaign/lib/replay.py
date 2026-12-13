# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Tier B+ replay of rendered bursts through the terminal host: file source, real time, serial. Stdlib only.

The host (modem_terminal_host) is started with input_device=file: and M110_MOCK_AUDIO_FILE=<render>; the control and data ports are connected like a DTE would, passively. A burst ends on the
host's own STW_FINAL_DONE line (the last window reached the DTE; printed for turbo-streamed bursts) plus a short grace, or, when that line never comes (bursts with their own routes, or an older
build), on NO DCD plus after_seconds; a hard cap bounds every run. The host log and the DTE bytes are kept per run. One host at a time: a loaded machine starves the decode thread.
"""
from __future__ import annotations

import os
import re
import select
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from . import score, tools

INTERLEAVE_LETTER = {"short": "S", "long": "L", "ultra-short": "U", "zero": "Z"}

CONF_TEMPLATE = """position_id=M110-REPLAY-{key}
advertised_address=127.0.0.1
control_port={control_port}
data_port={data_port}
advertisement_interval_ms=5000
discovery_enabled=false
protocol_loopback=false
receive_only=true
input_device=file:
receive_level_percent=100
data_rate={data_rate}
idle_keepalive_ms=0
"""


def data_rate_of(cell: dict) -> str:
    return cell["rate"] + INTERLEAVE_LETTER[cell["interleave"]]


def build_conf(key: str, control_port: int, data_port: int, data_rate: str, replay: dict, column: dict) -> str:
    """The host configuration for one run: fixed lines, then the replay-wide conf, then the column's conf (later keys win)."""
    text = CONF_TEMPLATE.format(key=re.sub(r"[^A-Za-z0-9_-]", "-", key)[:48], control_port=control_port, data_port=data_port, data_rate=data_rate)
    merged = dict(replay.get("conf", {}))
    merged.update(column.get("conf", {}))
    return text + "".join(f"{name}={value}\n" for name, value in merged.items())


def parse_host_log(text: str) -> dict:
    """Facts from the host log: window arbitration counts (two-receiver builds), end-of-burst and final-window times, late-stall lines. Missing lines give None or 0."""
    bursts = [[int(a), int(b), int(c)] for a, b, c in re.findall(r"STW_DUAL burst windows=(\d+) from_second=(\d+) switches=(\d+)", text)]
    depth = [int(x) for x in re.findall(r"max_cmd_depth=(\d+)", text)]

    def last_ms(pattern: str):
        found = re.findall(pattern + r" t=(\d+) ms", text)
        return int(found[-1]) if found else None

    return {"windows": sum(b[0] for b in bursts), "from_second": sum(b[1] for b in bursts), "switches": sum(b[2] for b in bursts),
            "second_no_decode": len(re.findall(r"second receiver has no decode", text)), "second_behind": len(re.findall(r"second receiver behind", text)),
            "max_cmd_depth": max(depth) if depth else None, "capture_stalls": len(re.findall(r"capture stall", text)),
            "stw_end_ms": last_ms("STW_END"), "stw_final_ms": last_ms("STW_FINAL"), "stw_final_done_ms": last_ms("STW_FINAL_DONE"),
            "stw_final_done_seen": "STW_FINAL_DONE" in text, "rx_time": [line[:160] for line in text.splitlines() if line.startswith("STW_RX_TIME")][:4],
            "capture_buffer": next((line[:120] for line in text.splitlines() if "WASAPI capture buffer" in line), None)}


def run_one(host_command: list[str], wav: Path, payload: bytes, data_rate: str, tag: str, column: dict, replay: dict, duration: float, ports: tuple[int, int], out: Path | None) -> dict:
    """Replays one rendered, padded file through one host column. Returns the record (exact, bytes, bit errors, host-log facts, seconds)."""
    control_port, data_port = ports
    tmp = Path(tempfile.mkdtemp(prefix="replay-"))
    conf = tmp / "host.conf"
    conf.write_text(build_conf(tag, control_port, data_port, data_rate, replay, column), encoding="ascii")
    env = tools.child_env()
    env["M110_MOCK_AUDIO_FILE"] = str(wav)
    log_path = tmp / "host.log"
    log = log_path.open("w", encoding="utf-8")
    flags = 0x00004000 if os.name == "nt" else 0   # ABOVE_NORMAL_PRIORITY_CLASS on Windows
    host = subprocess.Popen([*host_command, "--config", str(conf)], stdout=log, stderr=subprocess.STDOUT, env=env, creationflags=flags)
    record: dict = {"decoder": column["name"], "exit": None}
    sockets: dict = {}
    data = bytearray()
    status: list = []
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            time.sleep(0.3)
            if host.poll() is not None or "MODEM READY" in log_path.read_text(encoding="utf-8", errors="replace"):
                break
        if host.poll() is not None:
            raise tools.ToolError(f"host exited early (code {host.returncode}): {log_path.read_text(encoding='utf-8', errors='replace')[-200:].strip()}")
        for role, port in (("control", control_port), ("data", data_port)):
            s = socket.create_connection(("127.0.0.1", port), 10.0)
            s.setblocking(False)
            sockets[s] = role
        t0 = time.monotonic()
        state = {"pending": bytearray(), "seen_rx": False, "ended_at": None, "final_at": None}

        def pump(seconds: float) -> None:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                readable, _, _ = select.select(list(sockets), [], [], 0.2)
                for s in readable:
                    try:
                        chunk = s.recv(8192)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        continue
                    if sockets[s] == "data":
                        data.extend(chunk)
                        continue
                    state["pending"].extend(chunk)
                    while b"\n" in state["pending"]:
                        i = state["pending"].index(b"\n")
                        line = bytes(state["pending"][:i]).rstrip(b"\r").decode("ascii", "replace")
                        del state["pending"][: i + 1]
                        if line.startswith("STATUS:RX:"):
                            status.append((round(time.monotonic() - t0, 2), line))
                            if "NO DCD" in line and state["seen_rx"]:
                                state["ended_at"] = time.monotonic()
                            elif "NO DCD" not in line:
                                state["seen_rx"] = True
                if state["final_at"] is None and "STW_FINAL_DONE" in log_path.read_text(encoding="utf-8", errors="replace"):
                    state["final_at"] = time.monotonic()

        hard_stop = t0 + duration + float(replay["cap_seconds"])
        while time.monotonic() < hard_stop:
            pump(0.5)
            now = time.monotonic()
            if state["final_at"] is not None and now - state["final_at"] >= float(replay["final_done_grace_seconds"]):
                break
            if state["final_at"] is None and state["ended_at"] is not None and now - state["ended_at"] >= float(replay["after_seconds"]):
                break
        pump(0.5)
        errors, compared, missing = score.bit_errors(payload, bytes(data))
        record.update({"exact": bytes(data) == payload, "exact_bytes": bytes(data) == payload, "bytes": len(data), "bit_errors": errors, "compared_bits": compared, "missing_bytes": missing,
                       "extra_bytes": score.extra_bytes(payload, bytes(data)), "status": status[:12], "seconds": round(time.monotonic() - t0, 1), "ended_on": "final_done" if state["final_at"] else ("no_dcd_tail" if state["ended_at"] else "cap")})
    except (tools.ToolError, OSError) as error:
        record.update({"exact": False, "exact_bytes": False, "bytes": len(data), "bit_errors": 8 * len(payload), "compared_bits": 0, "missing_bytes": len(payload), "extra_bytes": 0, "error": str(error)})
    finally:
        for s in sockets:
            s.close()
        host.terminate()
        try:
            host.wait(10)
        except subprocess.TimeoutExpired:
            host.kill()
        record["exit"] = host.returncode
        log.close()
    text = log_path.read_text(encoding="utf-8", errors="replace")
    record.update(parse_host_log(text))
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{tag}.{column['name']}.log").write_text(text, encoding="utf-8")
        (out / f"{tag}.{column['name']}.bin").write_bytes(bytes(data))
    return record
