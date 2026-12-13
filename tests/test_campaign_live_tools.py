# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Smokes for the live-capture bank's Python tools (tests/campaign/tools/clip_decode.py and raw_sweep.py).

No modem: a fake m110_app_decode (a Python script) prints the decoder's lines or writes its live JSON
from a scenario file, so the parsing, the privacy defaults, the clip cutting (the tail after a loss
of lock, the hour overlap's dedupe, the file-end truncation), the clock-aware matching and the
sweep's listing are checked on any machine.

    python3 -m unittest discover -s tests -p 'test_campaign_live*.py' -v
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

TOOLS = Path(__file__).resolve().parent / "campaign" / "tools"
RATE = 48000

FAKE_APP = r'''
import json, os, sys
args = sys.argv[1:]
scenario = json.loads(open(os.environ["FAKE_SCENARIO"], encoding="utf-8").read())
capture = args[0]
if "--receiver" in args and args[args.index("--receiver") + 1] == "live":
    out = args[args.index("--json") + 1]
    name = os.path.basename(capture)
    with open(out, "w", encoding="utf-8") as f:
        for record in scenario["files"].get(name, []):
            f.write(json.dumps(record) + "\n")
    print("live_summary bursts=%d" % len(scenario["files"].get(name, [])))
    sys.exit(0)
hex_octets = "--payload-hex" in args
import hashlib
p1 = bytes.fromhex(scenario["pass1"]); p2 = bytes.fromhex(scenario["pass2"])
print("burst=0 start=1.000 timing=streaming correlation=0.900 frequency_offset_hz=-1.50 preamble_symbol=1 detected_segment=1 countdown=1 first_body_symbol=1435 supporting_segments=3 mode=300/long")
for pass_index, data in ((1, p1), (2, p2)):
    print("two_pass pass=%d mode=300/long blocks=3 bytes=%d eom_exact=1 eom_bit_errors=0 agreement=0.999 exact=0 bit_errors=0 missing=0" % (pass_index, len(data)))
    if hex_octets:
        print("two_pass_payload pass=%d octets=%d eom=found eom_bit_errors=0 hex=%s" % (pass_index, len(data), data.hex()))
    else:
        print("two_pass_payload pass=%d octets=%d eom=found eom_bit_errors=0 sha256=%s" % (pass_index, len(data), hashlib.sha256(data).hexdigest()))
print("two_pass_clock est_ppm=63.50 quality=7.2 windows=93 converged=1")
print("two_pass_choice=second_pass")
print("  payload_hex=%s" % p2.hex())
print("  payload_ascii=...")
print("  eom=found eom_bit_errors=0")
'''


def write_raw(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as dst:
        dst.setnchannels(1)
        dst.setsampwidth(2)
        dst.setframerate(RATE)
        dst.writeframes(bytes(2 * int(seconds * RATE)))


def live_record(begin_s: float, end_reason: str, blocks: int, octets: int, mode: str = "300/long") -> dict:
    begin = int(begin_s * RATE)
    end_block = begin // 240 + blocks * 1152 // 240  # 1152 samples per 300L ... a block every 4.8 s at 300L: 230400 samples; keep it simple: blocks x 960 blocks of 240
    end_block = begin // 240 + blocks * 960
    return {"burst": 0, "sequence": 1, "mode": mode, "begin_sample": begin, "begin_block": begin // 240, "dcd_block": end_block if end_reason == "eom" else -1,
            "no_dcd_block": end_block, "end_reason": end_reason, "eom": end_reason == "eom", "octets": octets, "exact": False, "blocks": blocks}


class Rig:
    def __init__(self, temp: Path):
        self.temp = temp
        self.fake = temp / "fake_app.py"
        self.fake.write_text(FAKE_APP, encoding="utf-8")
        self.scenario = temp / "scenario.json"
        self.wrapper = temp / ("fake_app.cmd" if os.name == "nt" else "fake_app.sh")
        if os.name == "nt":
            self.wrapper.write_text(f'@"{sys.executable}" "{self.fake}" %*\n', encoding="utf-8")
        else:
            self.wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.fake}" "$@"\n', encoding="utf-8")
            self.wrapper.chmod(0o755)

    def run(self, tool: str, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, FAKE_SCENARIO=str(self.scenario), GIT_CONFIG_COUNT="0")
        return subprocess.run([sys.executable, str(TOOLS / tool), str(self.wrapper), *args], capture_output=True, text=True, env=env, check=False)


class ClipDecodeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.rig = Rig(self.base)
        self.p1 = bytes(range(64))
        self.p2 = bytes(range(64)) + b"\x01"
        self.rig.scenario.write_text(json.dumps({"pass1": self.p1.hex(), "pass2": self.p2.hex()}), encoding="utf-8")
        self.clip = self.base / "20261030T224523Z_ic9100-a_300L.wav"
        write_raw(self.clip, 1.0)

    def test_digests_by_default_and_octets_only_with_hex(self):
        result = self.rig.run("clip_decode.py", str(self.clip), "--out", str(self.base / "out"))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema"], "m110-clip-decode/2")
        self.assertFalse(report["octets_in_the_clear"])
        self.assertNotIn("hex", report["passes"]["1"])
        self.assertEqual(report["passes"]["1"]["sha256"], hashlib.sha256(self.p1).hexdigest())
        self.assertNotIn("hex", report["delivered"])
        self.assertEqual(report["delivered"]["sha256"], hashlib.sha256(self.p2).hexdigest())
        self.assertFalse(report["pass_agreement"]["identical"])
        self.assertIsNone(report["pass_agreement"]["differing_octets"])
        self.assertEqual((self.base / "out" / "20261030T224523Z_ic9100-a_300L.offline.bin").read_bytes(), self.p2)
        hexed = json.loads(self.rig.run("clip_decode.py", str(self.clip), "--hex").stdout)
        self.assertTrue(hexed["octets_in_the_clear"])
        self.assertEqual(hexed["passes"]["1"]["hex"], self.p1.hex())
        self.assertEqual(hexed["delivered"]["hex"], self.p2.hex())
        self.assertEqual(hexed["pass_agreement"]["differing_octets"], 1)

    def test_out_inside_a_git_work_tree_is_refused(self):
        repo = self.base / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True,
                       env=dict(os.environ, GIT_CONFIG_COUNT="0"))
        result = self.rig.run("clip_decode.py", str(self.clip), "--out", str(repo / "clips"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("git work tree", result.stderr)

    def test_live_comparison_reads_the_bank_sidecar_and_bin(self):
        self.clip.with_suffix(".json").write_text(json.dumps({"burst": {"mode": "300L", "end_reason": "eom", "eom_found": True}}), encoding="utf-8")
        self.clip.with_suffix(".bin").write_bytes(self.p2)
        report = json.loads(self.rig.run("clip_decode.py", str(self.clip)).stdout)
        self.assertTrue(report["live"]["identical_to_live"])
        self.assertEqual(report["live"]["differing_octets"], 0)


class RawSweepTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.rig = Rig(self.base)
        self.raw = self.base / "raw"
        self.raw.mkdir()

    def sweep(self, scenario: dict, *args: str) -> tuple[subprocess.CompletedProcess, dict]:
        self.rig.scenario.write_text(json.dumps(scenario), encoding="utf-8")
        out = self.base / "out"
        result = self.rig.run("raw_sweep.py", str(self.raw), "--out", str(out), *args)
        listing = json.loads((out / "sweep.json").read_text(encoding="utf-8")) if (out / "sweep.json").exists() else {}
        return result, listing

    def test_the_tail_after_a_loss_of_lock_runs_to_the_next_burst_or_the_cap(self):
        write_raw(self.raw / "20261030T220000Z_raw.wav", 400.0)
        records = [live_record(20.0, "eom", 2, 300), live_record(60.0, "loss_of_lock", 1, 180), live_record(100.0, "eom", 2, 300), live_record(200.0, "loss_of_lock", 1, 180)]
        result, listing = self.sweep({"files": {"20261030T220000Z_raw.wav": records}})
        self.assertEqual(result.returncode, 0, result.stderr)
        bursts = listing["bursts"]
        self.assertEqual(len(bursts), 4)
        self.assertTrue(all(b["missed"] for b in bursts))
        lost = bursts[1]
        self.assertTrue(lost["tail_after_loss_of_lock"])
        self.assertEqual(lost["clip_last"], int((100.0 - 10.0 + 2.0) * RATE))  # to the next burst less the pre-roll, plus the post-roll
        self.assertEqual(lost["end_sample"], int(60.0 * RATE) + 960 * 240)  # the -1 dcd_block ignored, no_dcd_block taken
        capped = bursts[3]
        self.assertTrue(capped["tail_after_loss_of_lock"])
        self.assertEqual(capped["clip_last"], int((200.0 + 180.0 + 2.0) * RATE))
        self.assertAlmostEqual(capped["tail_seconds"], 180.0 - 960 * 240 / RATE, places=2)
        clean = bursts[0]
        self.assertFalse(clean["tail_after_loss_of_lock"])
        self.assertEqual(clean["clip_last"], clean["end_sample"] + 2 * RATE)
        sidecar = json.loads((self.base / "out" / lost["clip"]).with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["schema"], "m110-raw-sweep/2")
        self.assertTrue(sidecar["clip"]["tail_after_loss_of_lock"])
        self.assertEqual(sidecar["burst"]["end_reason"], "loss_of_lock")
        self.assertEqual(sidecar["clip"]["utc_source"], "file_stamp")
        with wave.open(str(self.base / "out" / lost["clip"])) as w:
            self.assertEqual(w.getnframes(), lost["clip_last"] - lost["clip_first"])

    def test_a_burst_in_the_hour_overlap_is_listed_once_and_a_file_end_truncation_yields_to_the_whole_copy(self):
        write_raw(self.raw / "20261030T220000Z_raw.wav", 130.0)  # ends at 22:02:10
        write_raw(self.raw / "20261030T220150Z_raw.wav", 130.0)  # starts at 22:01:50: a 20 s overlap
        shared_a = live_record(125.0, "eom", 1, 100)  # 22:02:05 in the first file: its clip is cut by the file end
        shared_b = live_record(15.0, "eom", 1, 100)   # the same burst, 22:02:05, whole in the second file
        result, listing = self.sweep({"files": {"20261030T220000Z_raw.wav": [live_record(20.0, "eom", 1, 100), shared_a], "20261030T220150Z_raw.wav": [shared_b, live_record(60.0, "eom", 1, 100)]}})
        self.assertEqual(result.returncode, 0, result.stderr)
        bursts = listing["bursts"]
        self.assertEqual(len(bursts), 3)
        kept = [b for b in bursts if b["utc"].startswith("2026-10-30T22:02:05")]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["raw_file"], "20261030T220150Z_raw.wav")
        self.assertFalse(kept[0]["truncated_by_file_end"])
        self.assertEqual(kept[0]["duplicate_of"], "20261030T220000Z_raw.wav")
        self.assertEqual(listing["files_swept"], 2)

    def test_the_match_window_widens_with_the_offset_and_narrows_with_a_known_clock(self):
        write_raw(self.raw / "20261030T220000Z_raw.wav", 3700.0)
        clips = self.base / "bank"
        clips.mkdir()
        # The bank caught a burst at 23:00:04.5, 4.5 s from the nominal position of a burst 3600 s into the file.
        (clips / "20261030T225954Z_ic9100-a_300L.json").write_text(json.dumps({"burst": {"preamble_detect_utc": "2026-10-30T23:00:04.500000Z"}}), encoding="utf-8")
        records = [live_record(3600.0, "eom", 1, 100)]
        _, loose = self.sweep({"files": {"20261030T220000Z_raw.wav": records}}, "--clips", str(clips))
        self.assertFalse(loose["bursts"][0]["missed"])  # 3 s + 1000 ppm x 3600 s = 6.6 s window
        self.assertAlmostEqual(loose["bursts"][0]["match_window_seconds"], 6.6, places=1)
        _, tight = self.sweep({"files": {"20261030T220000Z_raw.wav": records}}, "--clips", str(clips), "--clock-ppm", "0")
        self.assertTrue(tight["bursts"][0]["missed"])  # 3 s + 100 ppm x 3600 s = 3.36 s window
        # A clock 1250 ppm SLOW (negative: positive ppm is a fast clock) spans more UTC per sample,
        # so the burst 3600 s into the file sits 4.5 s later than the nominal rate says.
        _, corrected = self.sweep({"files": {"20261030T220000Z_raw.wav": records}}, "--clips", str(clips), "--clock-ppm", "-1250")
        self.assertFalse(corrected["bursts"][0]["missed"])
        self.assertTrue(corrected["bursts"][0]["utc"].startswith("2026-10-30T23:00:04"))

    def test_a_clip_start_is_clock_corrected_and_says_so(self):
        write_raw(self.raw / "20261030T220000Z_raw.wav", 400.0)
        records = [live_record(300.0, "eom", 1, 100)]
        _, listing = self.sweep({"files": {"20261030T220000Z_raw.wav": records}}, "--clock-ppm", "-1250")
        burst = listing["bursts"][0]
        sidecar = json.loads((self.base / "out" / burst["clip"]).with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["clip"]["utc_source"], "file_stamp_clock_corrected")
        self.assertEqual(sidecar["clip"]["clock_ppm_applied"], -1250.0)
        self.assertIn("positive ppm", sidecar["clip"]["clock_convention"])
        # 290 s of samples at a clock 1250 ppm slow span 290.36 s of UTC.
        self.assertTrue(sidecar["clip"]["start_utc"].startswith("2026-10-30T22:04:50.36"))

    def test_out_inside_a_git_work_tree_is_refused(self):
        repo = self.base / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True,
                       env=dict(os.environ, GIT_CONFIG_COUNT="0"))
        write_raw(self.raw / "20261030T220000Z_raw.wav", 30.0)
        self.rig.scenario.write_text(json.dumps({"files": {}}), encoding="utf-8")
        result = self.rig.run("raw_sweep.py", str(self.raw), "--out", str(repo / "clips"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("git work tree", result.stderr)

    def test_a_straddler_no_overlap_covers_gets_a_warning(self):
        write_raw(self.raw / "20261030T220000Z_raw.wav", 60.0)
        _, listing = self.sweep({"files": {"20261030T220000Z_raw.wav": [live_record(50.0, "eom", 3, 300)]}})
        self.assertTrue(listing["bursts"][0]["truncated_by_file_end"])
        result = self.rig.run("raw_sweep.py", str(self.raw), "--out", str(self.base / "out2"))
        self.assertIn("cut at the file end", result.stderr)

    def test_a_bad_raw_file_is_a_clean_failure_and_the_listing_so_far_stays(self):
        with wave.open(str(self.raw / "20261030T220000Z_raw.wav"), "wb") as dst:
            dst.setnchannels(2)
            dst.setsampwidth(2)
            dst.setframerate(RATE)
            dst.writeframes(bytes(4 * RATE * 30))
        result, listing = self.sweep({"files": {"20261030T220000Z_raw.wav": [live_record(12.0, "eom", 1, 100)]}})
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected 16-bit mono", result.stderr)
        self.assertEqual(listing["files_swept"], 1)


if __name__ == "__main__":
    unittest.main()
