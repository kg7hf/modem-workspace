# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Unit tests for the two-burst scenario: splitting a receive stream into messages (lib/messages.py) and building the A + noise + B captures (make_next_burst_cards.py).

No modem, no hardware: events are synthetic and the stored renders are tiny synthetic WAV files.

    python3 -m unittest discover -s tests -p 'test_campaign*.py' -v
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

CAMPAIGN = Path(__file__).resolve().parent / "campaign"
sys.path.insert(0, str(CAMPAIGN))
sys.dont_write_bytecode = True

import make_lead_variants  # noqa: E402
import make_next_burst_cards  # noqa: E402
import run_file_smoke  # noqa: E402
from lib import messages, wavio  # noqa: E402

A_BYTES, B_BYTES = bytes(range(0, 200)) , bytes(range(100, 255))


class AssignMessagesTests(unittest.TestCase):
    def test_two_clean_messages_are_split_by_their_dcd_intervals(self):
        events = [(1.0, "rx", None), (2.0, "data", A_BYTES), (5.0, "nodcd", None), (20.0, "rx", None), (22.0, "data", B_BYTES), (25.0, "nodcd", None)]
        windows, orphans = messages.assign_messages(events)
        scored = messages.score_messages(windows, [A_BYTES, B_BYTES])
        self.assertEqual([m["exact"] for m in scored["messages"]], [True, True])
        self.assertEqual((scored["extra_windows"], orphans), (0, b""))

    def test_a_repair_that_lands_inside_the_next_message_corrupts_it(self):
        """The bug shape: B's DCD is on when A's repaired octets arrive, so they sit inside B's message."""
        events = [(1.0, "rx", None), (5.0, "nodcd", None), (18.0, "rx", None), (20.0, "data", A_BYTES), (21.0, "data", B_BYTES), (27.0, "nodcd", None)]
        windows, _ = messages.assign_messages(events)
        scored = messages.score_messages(windows, [A_BYTES, B_BYTES])
        self.assertEqual((scored["messages"][0]["bytes"], scored["messages"][0]["exact"]), (0, False))      # A delivered nothing
        self.assertEqual(scored["messages"][1]["bytes"], len(A_BYTES) + len(B_BYTES))                        # B carries A's octets
        self.assertFalse(scored["messages"][1]["exact"])

    def test_octets_just_after_a_no_dcd_belong_to_the_message_that_closed_and_are_reported_late(self):
        events = [(1.0, "rx", None), (5.0, "nodcd", None), (5.5, "data", A_BYTES)]
        windows, orphans = messages.assign_messages(events)
        self.assertEqual((bytes(windows[0]["data"]), windows[0]["late_bytes"], orphans), (A_BYTES, len(A_BYTES), b""))

    def test_octets_long_after_any_message_are_orphans(self):
        windows, orphans = messages.assign_messages([(1.0, "rx", None), (5.0, "nodcd", None), (30.0, "data", B_BYTES)])
        self.assertEqual((bytes(windows[0]["data"]), orphans), (b"", B_BYTES))

    def test_a_new_dcd_on_closes_the_open_window_at_that_moment(self):
        windows, _ = messages.assign_messages([(1.0, "rx", None), (2.0, "data", A_BYTES), (3.0, "rx", None), (4.0, "data", B_BYTES), (6.0, "nodcd", None)])
        self.assertEqual((windows[0]["off"], bytes(windows[0]["data"]), bytes(windows[1]["data"])), (3.0, A_BYTES, B_BYTES))

    def test_missing_and_extra_messages_are_counted(self):
        windows, _ = messages.assign_messages([(1.0, "rx", None), (2.0, "data", A_BYTES), (3.0, "nodcd", None)])
        scored = messages.score_messages(windows, [A_BYTES, B_BYTES])
        self.assertEqual((scored["messages"][1]["dcd_on_s"], scored["messages"][1]["byte_errors"]), (None, len(B_BYTES)))
        self.assertEqual(messages.score_messages(windows * 3, [A_BYTES])["extra_windows"], 2)

    def test_byte_errors_count_overlap_mismatches_and_length_differences(self):
        self.assertEqual(messages.byte_errors(b"abXd", b"abcd"), 1)
        self.assertEqual(messages.byte_errors(b"", b"abcd"), 4)
        self.assertEqual(messages.byte_errors(b"abcdXX", b"abcd"), 2)


class LeadVariantTests(unittest.TestCase):
    def test_the_lead_is_the_renders_own_first_samples(self):
        samples = list(range(100, 160))
        self.assertEqual(make_lead_variants.with_lead(samples, 0), samples)
        self.assertEqual(make_lead_variants.with_lead(samples, 3), [100, 101, 102] + samples)
        with self.assertRaises(make_lead_variants.inputs.InputError):
            make_lead_variants.with_lead(samples, 61)

    def test_lead_ranges_are_parsed_and_bad_ones_refused(self):
        self.assertEqual(make_lead_variants.parse_leads("0-19"), list(range(20)))
        self.assertEqual(make_lead_variants.parse_leads("5"), [5])
        with self.assertRaises(make_lead_variants.inputs.InputError):
            make_lead_variants.parse_leads("-3")

    def test_the_spec_lists_one_pinned_variant_per_lead_without_a_cut(self):
        with tempfile.TemporaryDirectory() as folder:
            inputs_dir = Path(folder) / "inputs"
            inputs_dir.mkdir()
            rng = random.Random(5)
            wavio.write_wav(inputs_dir / "S1.wav", 48000, [int(rng.gauss(0, 500)) for _ in range(48000)], 2, 1)
            base = Path(folder) / "base.json"
            base.write_text(json.dumps({"schema": "campaign.file-smoke.spec/1", "name": "base", "inputs_dir": str(inputs_dir), "builds": [], "payload": {"path": "p.bin", "sha256": "0" * 64},
                                        "cases": [{"id": "S1", "wav": "S1.wav", "wav_sha256": hashlib.sha256((inputs_dir / "S1.wav").read_bytes()).hexdigest(), "rate": "600S", "seconds": 1.0,
                                                   "cut_at": 480, "cut_frames": 10, "report_frames": 1}]}), encoding="utf-8")
            spec_out = Path(folder) / "lead.json"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(make_lead_variants.main(["--base-spec", str(base), "--case", "S1", "--leads", "0-3", "--out-dir", str(inputs_dir / "lead"), "--spec-out", str(spec_out)]), 0)
            cases = json.loads(spec_out.read_text(encoding="utf-8"))["cases"]
            self.assertEqual([c["id"] for c in cases], ["S1-lead00", "S1-lead01", "S1-lead02", "S1-lead03"])
            self.assertEqual(len({c["wav_sha256"] for c in cases}), 4)
            self.assertFalse({"cut_at", "cut_frames", "report_frames"} & set(cases[0]))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(make_lead_variants.main(["--base-spec", str(base), "--case", "S1", "--out-dir", str(inputs_dir / "lead"), "--spec-out", str(spec_out)]), 2)       # never overwritten


class HostRunTests(unittest.TestCase):
    def test_the_last_stw_diag_line_is_read_as_numbers(self):
        text = "x\nSTW_DIAG command_drops=0 octet_drops=0 late_octets=1 hold_timeouts=2 dte_busy=0 max_cmd_depth=0/262144\nSTW_DIAG command_drops=3 octet_drops=0 late_octets=152 hold_timeouts=0 dte_busy=7 max_cmd_depth=50/262144\n"
        self.assertEqual(run_file_smoke.parse_diag(text), {"command_drops": 3, "octet_drops": 0, "late_octets": 152, "hold_timeouts": 0, "dte_busy": 7})
        self.assertIsNone(run_file_smoke.parse_diag("no diagnostics here\n"))

    def test_a_clean_closing_diag_line_is_not_a_gap_line_but_late_octets_are(self):
        clean = "STW_DIAG command_drops=0 octet_drops=0 late_octets=0 hold_timeouts=0 dte_busy=0\n"
        late = "STW_DIAG command_drops=0 octet_drops=0 late_octets=152 hold_timeouts=0 dte_busy=0\n"
        self.assertEqual(run_file_smoke.classify(run_file_smoke.gap_lines_of(clean)), "no_gap_logged")
        self.assertEqual(len(run_file_smoke.gap_lines_of(late)), 1)

    def test_the_port_pool_skips_unbindable_and_claimed_ports(self):
        pool = run_file_smoke.PortPool(50000)
        blocked = {50000, 50003}                 # as if Windows had reserved them
        pool.bindable = lambda port: port not in blocked                 # type: ignore[method-assign]
        first = pool.acquire()
        second = pool.acquire()
        self.assertEqual((first, second), ((50004, 50005), (50006, 50007)))      # (50000, 50001) and (50002, 50003) each contain a blocked port
        pool.release(first[0])
        self.assertNotIn(first[0], pool.claimed)
        pool.limit = pool.next_port
        with self.assertRaises(RuntimeError):
            pool.acquire()


class NextBurstCardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.inputs = Path(self.temp.name) / "inputs"
        self.inputs.mkdir()
        rng = random.Random(3)
        cases = []
        for card in ("A1", "B1"):
            samples = [int(rng.gauss(0, 2000)) for _ in range(3 * 48000)]        # 3 s; A's burst is taken to end at 2.0 s, leaving 1 s of noise
            wavio.write_wav(self.inputs / f"{card}.wav", 48000, samples, 2, 1)
            cases.append({"id": card, "wav": f"{card}.wav", "wav_sha256": hashlib.sha256((self.inputs / f"{card}.wav").read_bytes()).hexdigest(), "rate": "600S", "seconds": 3.0})
        (self.inputs / "payload.bin").write_bytes(b"\x01" * 512)
        self.payload = {"path": "payload.bin", "sha256": hashlib.sha256(b"\x01" * 512).hexdigest()}
        self.base = Path(self.temp.name) / "base.json"
        self.base.write_text(json.dumps({"schema": "campaign.file-smoke.spec/1", "name": "base", "inputs_dir": str(self.inputs), "payload": self.payload, "builds": [], "cases": cases}), encoding="utf-8")
        self.out = self.inputs / "next"
        self.spec_out = Path(self.temp.name) / "next.json"

    def run_main(self, *extra):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return make_next_burst_cards.main(["--base-spec", str(self.base), "--a", "A1", "--b", "B1", "--a-end", "2.0", "--out-dir", str(self.out), "--spec-out", str(self.spec_out), *extra])

    def test_captures_have_the_requested_gap_and_a_spec_naming_both_messages(self):
        self.assertEqual(self.run_main("--gaps", "1.5,4"), 0)
        spec = json.loads(self.spec_out.read_text(encoding="utf-8"))
        self.assertEqual([c["seconds"] for c in spec["cases"]], [3.0 + 0.5 + 3.0, 3.0 + 3.0 + 3.0])         # gap minus the 1 s of tail A carries is the noise inserted
        case = spec["cases"][0]
        self.assertEqual([m["id"] for m in case["messages"]], ["A", "B"])
        self.assertEqual((case["cut_at"], case["cut_frames"], case["report_frames"]), (215040, 3100, 192))
        rate, channels, width, samples = wavio.read_wav(self.inputs / case["wav"])
        self.assertEqual((rate, len(samples)), (48000, int(round(case["seconds"] * 48000))))
        self.assertNotIn("payload", spec)

    def test_building_twice_gives_the_same_bytes(self):
        self.assertEqual(self.run_main("--gaps", "1.5"), 0)
        first = json.loads(self.spec_out.read_text(encoding="utf-8"))["cases"][0]["wav_sha256"]
        self.out = self.inputs / "next2"
        self.assertEqual(self.run_main("--gaps", "1.5"), 0)
        self.assertEqual(json.loads(self.spec_out.read_text(encoding="utf-8"))["cases"][0]["wav_sha256"], first)

    def test_a_gap_shorter_than_the_tail_and_an_existing_folder_are_refused(self):
        self.assertEqual(self.run_main("--gaps", "0.5"), 2)
        self.assertFalse((self.out / "next-A1-B1-gap0.5s.wav").exists())
        self.out.mkdir()
        self.assertEqual(self.run_main("--gaps", "1.5"), 2)


if __name__ == "__main__":
    unittest.main()
