# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

from __future__ import annotations

import importlib.util
import json
import math
import io
from pathlib import Path
import sys
import tempfile
import tarfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("continuous", ROOT / "tools/ci/continuous_dwells.py")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class ContinuousPlanningTests(unittest.TestCase):
    def test_all_is_eleven_whole_realizations_with_no_fake_75_siso(self):
        chosen = c.select("all", c.catalog()["cases"])
        self.assertEqual(len(chosen), 11)
        self.assertNotIn("75L:siso", chosen)
        for bad in ("", "75L:siso", "600L:siso,600L:siso", "600L:unknown"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.select(bad, c.catalog()["cases"])



    def test_pn11_matches_original_bit_generator_across_period(self):
        reg, expected = 0x7ff, bytearray()
        for _ in range(4099):
            byte = 0
            for _ in range(8):
                bit = reg & 1
                feedback = ((reg >> 10) ^ (reg >> 8)) & 1
                reg = ((reg << 1) | feedback) & 0x7ff
                byte = ((byte << 1) | bit) & 255
            expected.append(byte)
        self.assertEqual(c.pn11(4099), expected)

    def test_catalog_is_full_hour_with_original_frame_counts(self):
        for row in c.catalog()["cases"].values():
            self.assertEqual(row["payload_seconds"], 3600)
            self.assertEqual(row["files"]["payload.bin"]["bytes"], row["rate"] * 3600 // 8)
            self.assertGreater(row["pcm"]["frames"], 3600 * 48000)
            self.assertEqual(row["expected_stream_blocks"], 751)


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.row = c.catalog()["cases"]["600L"]
        self.payload = bytes(12500)  # 100000 compared bits: exactly one allowed SISO bit error.

    def log(self, engine="siso", received=None, eom="found", blocks=751, bad=41, lock=0):
        received = self.payload if received is None else received
        text = (f"burst=1 mode=600/long\n  equalizer_engine={engine} anchor=earliest\n"
                f"  stream_release=none stream_blocks={blocks} stream_bytes={len(received)}\n"
                f"  payload_hex={received.hex()}\n  eom={eom}\n"
                f"stream_summary loss_of_lock={lock} max_bad_frames={bad}\n"
                "summary decoded_bursts=1 audio_quality=pass\n")
        path = self.root / "decode.log"
        path.write_text(text)
        return path

    def score(self, engine="siso", limit=None, **kwargs):
        return c.parse_log(self.log(engine=engine, **kwargs), self.payload, self.row, engine, 1, 1200, limit)

    def test_siso_inclusive_ber_boundary_allows_nonexact_exit_one(self):
        one_error = b"\x01" + self.payload[1:]
        two_errors = b"\x03" + self.payload[1:]
        self.assertEqual(self.score(received=one_error)["status"], "passed")
        self.assertEqual(self.score(received=two_errors)["status"], "failed")

    def test_siso_requires_complete_payload_and_eom(self):
        for kwargs in ({"received": self.payload[:-1]}, {"received": self.payload + b"\x00"}, {"eom": "not-found"}):
            with self.subTest(kwargs=list(kwargs)):
                self.assertEqual(self.score(**kwargs)["status"], "failed")

    def test_adaptive_ber_is_informational_but_ride_through_is_required(self):
        changed = bytes([255]) * len(self.payload)
        self.assertEqual(self.score(engine="adaptive", limit=50, received=changed)["status"], "passed")
        for kwargs in ({"blocks": 750}, {"lock": 1}, {"bad": 51}, {"received": self.payload[:-1]}):
            self.assertEqual(self.score(engine="adaptive", limit=50, **kwargs)["status"], "failed")

    def test_unspecified_well_below_limit_requires_review(self):
        self.assertEqual(self.score(engine="adaptive")["status"], "needs-review")
        self.assertEqual(self.score(engine="adaptive", bad=250)["status"], "failed")

    def test_approved_adaptive_limit_and_warning_boundaries(self):
        self.assertEqual(c.catalog()["adaptive_max_bad_frames"], 95)
        for bad, status, warning in ((59, "passed", False), (60, "passed", True),
                                     (95, "passed", True), (96, "failed", True)):
            result = self.score(engine="adaptive", limit=95, bad=bad)
            self.assertEqual(result["status"], status)
            self.assertEqual(bool(result["warnings"]), warning)
        self.assertEqual(self.score(engine="siso", bad=1000)["warnings"], [])

    def test_partial_duplicate_and_wrong_engine_logs_cannot_pass(self):
        path = self.log()
        self.assertEqual(c.parse_log(path, self.payload, self.row, "adaptive", 0, 100, None)["status"], "failed")
        with self.assertRaises(OSError):
            c.parse_log(self.root / "absent", self.payload, self.row, "siso", 0, 100, None)

    def test_duplicate_burst_and_truncated_log_rejected(self):
        path = self.log()
        original = path.read_text()
        for text in (original + "burst=2 mode=600/long\n", original.replace("summary decoded_bursts=1 audio_quality=pass\n", "")):
            path.write_text(text)
            with self.assertRaises(ValueError):
                c.parse_log(path, self.payload, self.row, "siso", 0, 100, None)

    def test_process_crash_and_wrong_mode_are_failures(self):
        path = self.log()
        for code in (-9, 2):
            self.assertEqual(c.parse_log(path, self.payload, self.row, "siso", code, 100, None)["status"], "failed")
        path.write_text(path.read_text().replace("mode=600/long", "mode=300/long"))
        self.assertEqual(c.parse_log(path, self.payload, self.row, "siso", 0, 100, None)["status"], "failed")

    def test_pool_keeps_unresolved_and_modes_engines_separate(self):
        result = self.score()
        result.update(compared_bits=270000, bit_errors=0)
        pooled = c.pool([result])["by_mode_engine"]["600L:siso"]
        self.assertEqual(pooled["verdict"], "PASS (unresolved)")
        self.assertAlmostEqual(pooled["upper95_ber"], -math.log(.05) / 270000)
        adaptive = dict(result, engine="adaptive")
        self.assertEqual(len(c.pool([result, adaptive])["by_mode_engine"]), 2)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            c.pool([result, result])

    def test_poisson_existing_nonzero_reference(self):
        self.assertAlmostEqual(c.poisson_upper95(1), 4.743864518390577, places=10)
        self.assertAlmostEqual(c.poisson_upper95(10), 16.96221923572191, places=9)

    @unittest.skipUnless(sys.platform == "linux", "Linux process-tree and peak-RSS contract")
    def test_timeout_stops_decoder_and_memory_gate_starts_nothing(self):
        with patch.object(c, "memory_snapshot", return_value={"available_mib": 2000, "raw_available_mib": 2000, "events": {"oom_kill": 0}}):
            with self.assertRaises(TimeoutError):
                c.execute([sys.executable, "-c", "import time; time.sleep(10)"], self.root / "timeout.log", .1, 1000, None)
        self.assertEqual(json.loads((self.root / "memory.json").read_text())["event_deltas"]["oom_kill"], 0)
        with patch.object(c, "memory_snapshot", return_value={"available_mib": 100, "raw_available_mib": 100, "events": {}}), patch.object(c.subprocess, "Popen") as process:
            with self.assertRaisesRegex(ValueError, "memory"):
                c.execute(["unused"], self.root / "never.log", 1, 1000, None)
            process.assert_not_called()

    def test_launch_error_survives_failed_final_memory_write(self):
        launch_error = FileNotFoundError("decoder absent")
        write_error = OSError("memory record disk full")
        with patch.object(c.sys, "platform", "linux"), \
             patch.object(c, "memory_snapshot", return_value={"available_mib": 2000, "raw_available_mib": 2000, "events": {}}), \
             patch.object(c.subprocess, "Popen", side_effect=launch_error), \
             patch.object(c, "save", side_effect=[None, write_error]):
            with self.assertRaises(FileNotFoundError) as caught:
                c.execute(["missing-decoder"], self.root / "launch.log", 1, 1000, None)
        self.assertIs(caught.exception, launch_error)
        self.assertIs(caught.exception.__cause__, write_error)

    @unittest.skipUnless(sys.platform == "linux", "Linux process-tree contract")
    def test_timeout_survives_failed_final_memory_write(self):
        write_error = OSError("memory record disk full")
        with patch.object(c, "memory_snapshot", return_value={"available_mib": 2000, "raw_available_mib": 2000, "events": {}}), \
             patch.object(c, "save", side_effect=[None, write_error]):
            with self.assertRaises(TimeoutError) as caught:
                c.execute([sys.executable, "-c", "import time; time.sleep(10)"], self.root / "timeout.log", .01, 1000, None)
        self.assertIs(caught.exception.__cause__, write_error)

    @unittest.skipUnless(sys.platform == "linux", "Linux wait4 contract")
    def test_failed_final_memory_write_cannot_turn_into_success(self):
        with patch.object(c, "memory_snapshot", return_value={"available_mib": 2000, "raw_available_mib": 2000, "events": {}}), \
             patch.object(c, "save", side_effect=[None, OSError("memory record disk full")]):
            with self.assertRaisesRegex(OSError, "memory record disk full"):
                c.execute([sys.executable, "-c", "pass"], self.root / "success.log", 5, 1000, None)


class MemoryAdmissionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mib = 2**20
        self.stat = dict(anon=64, file=2300, shmem=30, file_mapped=35, file_dirty=0,
                         file_writeback=0, inactive_file=1270, active_file=1000, unevictable=0)
        self.write(limit=3072, current=2400)

    def write(self, limit=3072, current=2400, host=14000):
        (self.root / "memory.max").write_text("max" if limit is None else str(limit * self.mib))
        (self.root / "memory.current").write_text(str(current * self.mib))
        (self.root / "memory.stat").write_text("\n".join(f"{key} {value * self.mib}" for key, value in self.stat.items()))
        (self.root / "memory.events").write_text("oom 0\noom_kill 0\nmax 100\n")
        (self.root / "meminfo").write_text(f"MemAvailable: {host * 1024} kB\n")

    def snapshot(self):
        return c.memory_snapshot(self.root, self.root / "meminfo")

    def test_clean_active_and_inactive_cache_no_longer_causes_false_refusal(self):
        snapshot = self.snapshot()
        self.assertEqual(snapshot["raw_available_mib"], 672)
        self.assertEqual(snapshot["available_mib"], 2907)
        with patch.object(c, "memory_snapshot", return_value=snapshot):
            record = c.memory_admission(2048, self.root / "decision.json")
        self.assertTrue(record["admitted"])
        self.assertEqual(json.loads((self.root / "decision.json").read_text())["before"], snapshot)

    def test_anonymous_pressure_is_still_refused_before_launch(self):
        self.stat.update(anon=2300, file=100, shmem=30, inactive_file=70, active_file=0, file_mapped=0)
        self.write()
        with patch.object(c, "memory_snapshot", return_value=self.snapshot()), \
                patch.object(c.sys, "platform", "linux"), patch.object(c.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(ValueError, "no decoder started"):
                c.execute(["never"], self.root / "decode.log", 1, 2048, None)
        launch.assert_not_called()
        self.assertFalse(json.loads((self.root / "memory.json").read_text())["admitted"])

    def test_dirty_mapped_shmem_and_unevictable_pages_are_not_credited(self):
        self.stat.update(file=2400, shmem=400, inactive_file=1500, active_file=500,
                         file_mapped=500, file_dirty=400, file_writeback=300, unevictable=100)
        self.write()
        self.assertEqual(self.snapshot()["reclaimable_file_bytes"], 700 * self.mib)
        self.assertEqual(self.snapshot()["available_mib"], 1372)

    def test_host_pressure_and_unlimited_cgroup_are_bounded_by_memavailable(self):
        for limit in (3072, None):
            self.write(limit=limit, host=800)
            self.assertEqual(self.snapshot()["available_mib"], 800)

    def test_credit_is_clamped_for_inconsistent_counter_snapshots(self):
        self.write(current=10)
        self.assertEqual(self.snapshot()["available_mib"], 3072)
        self.stat["shmem"] = 3000
        self.write(current=3100)
        self.assertEqual(self.snapshot()["available_mib"], 0)

    def test_missing_invalid_counters_fail_closed_and_retain_diagnostic(self):
        for name, text in (("memory.stat", "anon 42"), ("memory.current", "-1"),
                           ("meminfo", "MemFree: 10000000 kB"), ("memory.events", "oom -1")):
            self.write()
            (self.root / name).write_text(text)
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.snapshot()
        with patch.object(c, "memory_snapshot", side_effect=OSError("missing cgroup")):
            with self.assertRaises(OSError):
                c.memory_admission(2048, self.root / "decision.json")
        record = json.loads((self.root / "decision.json").read_text())
        self.assertFalse(record["admitted"])
        self.assertIn("missing cgroup", record["error"])


class InputArchiveTests(unittest.TestCase):
    def test_corrupt_archive_payload_never_publishes_a_cache_entry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            row = {"mode": "75L", "files": {name: {"bytes": 1, "sha256": "0" * 64}
                                             for name in ("capture.wav", "payload.bin")}}
            archive = root / "corrupt.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for name in row["files"]:
                    member = tarfile.TarInfo(name)
                    member.size = 1
                    tar.addfile(member, io.BytesIO(b"x"))
            original = archive.read_bytes()
            with self.assertRaisesRegex(ValueError, "changed continuous input"):
                c.extract(archive, row, root / "cache")
            self.assertEqual(list((root / "cache").iterdir()), [])
            self.assertEqual(archive.read_bytes(), original)

    def test_archive_rejects_foreign_members_links_and_changed_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            row = dict(c.catalog()["cases"]["75L"])
            row["files"] = {name: {"bytes": 1, "sha256": "unused"} for name in ("capture.wav", "payload.bin")}
            archive = root / "input.tar.gz"
            for bad in ("../escape", "capture.wav"):
                with tarfile.open(archive, "w:gz") as tar:
                    for name in (bad, "payload.bin"):
                        member = tarfile.TarInfo(name)
                        member.size = 1
                        if bad == "capture.wav" and name == bad:
                            member.type, member.linkname = tarfile.SYMTYPE, "/elsewhere"
                        tar.addfile(member, io.BytesIO(b"x"))
                with self.assertRaises(ValueError):
                    c.extract(archive, row, root / "cache")
            with self.assertRaisesRegex(ValueError, "archive hash"):
                c.extract(archive, row, root / "cache", "wrong")
            self.assertFalse((root / "escape").exists())

    def test_cached_inputs_are_reverified_even_without_extraction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            row = c.catalog()["cases"]["75L"]
            destination = root / (row["mode"] + "-" + row["files"]["capture.wav"]["sha256"])
            destination.mkdir()
            (destination / "capture.wav").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed continuous input"):
                c.extract(root / "absent-archive", row, root)


if __name__ == "__main__":
    unittest.main()
