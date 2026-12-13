# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Graceful stop of a console host on Windows, so that it prints its closing diagnostics (stdlib and ctypes only).

A terminal host stops on Ctrl+C and prints its STW_DIAG counters (hold timeouts, late octets, drops) when it does; a killed host prints nothing. Each host runs with its own hidden console
(CREATE_NO_WINDOW), the runner attaches to that console for a moment and generates CTRL_C_EVENT there. The runner itself must not ignore Ctrl+C before it starts hosts (children inherit
the flag), so call enable_ctrl_c() once at start. Console attachment is process-wide, so stops are serialised.
"""
from __future__ import annotations

import ctypes
import subprocess
import threading
import time

CREATE_NO_WINDOW = 0x08000000
ATTACH_PARENT_PROCESS = 0xFFFFFFFF
_lock = threading.Lock()


def enable_ctrl_c() -> None:
    """Clears an inherited 'ignore Ctrl+C' flag of this process, which hosts started afterwards would inherit."""
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)


def request_stop(pid: int) -> bool:
    """Sends Ctrl+C to the console of process pid; False when the console could not be attached."""
    kernel = ctypes.windll.kernel32
    with _lock:
        kernel.FreeConsole()
        if not kernel.AttachConsole(pid):
            kernel.AttachConsole(ATTACH_PARENT_PROCESS)
            return False
        try:
            kernel.SetConsoleCtrlHandler(None, True)       # we are on that console now and must not stop ourselves
            kernel.GenerateConsoleCtrlEvent(0, 0)
            time.sleep(0.3)
        finally:
            kernel.FreeConsole()
            kernel.SetConsoleCtrlHandler(None, False)
            kernel.AttachConsole(ATTACH_PARENT_PROCESS)    # best effort: give an interactive runner its console back
        return True


def stop(process: subprocess.Popen, wait_seconds: float = 10.0) -> str:
    """'exited' (it had already gone), 'graceful' (Ctrl+C worked) or 'killed' (it had to be terminated)."""
    if process.poll() is not None:
        return "exited"
    for _ in range(3):      # a Ctrl+C can be lost (the host is not yet waiting for it, or the console was busy): ask again before giving up
        if request_stop(process.pid):
            try:
                process.wait(wait_seconds)
                return "graceful"
            except subprocess.TimeoutExpired:
                continue
        time.sleep(0.5)
    process.terminate()
    try:
        process.wait(10)
    except subprocess.TimeoutExpired:
        process.kill()
    return "killed"
