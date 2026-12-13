# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Synthetic corruption tests for retained PREPARE/PLAY campaign auditing."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent / "campaign"))
from lib.prepared import Evidence, EvidenceError, audit, markdown, relative_path
import run_prepared_comparison as cli


class PreparedComparison(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "evidence"
        self.root.mkdir()
        self.spec = {
            "schema": "prepared-comparison.spec/1", "id": "fixture",
            "format": {"sample_rate_hz": 48000, "usb_bits": 16, "usb_channels": 2, "payload_bytes": 4},
            "cells": [{"id": "Z7", "description": "zero clock"}],
            "cards": "cards.json", "expectations": "expected.json",
            "runs": [{"id": "first", "directory": "first"}],
            "preparation": {"jobs": "jobs.json", "results": "prepare.jsonl", "host_wavs": "wav", "journals": "journal"},
        }
        content = b"deterministic host reference bytes"
        self.digest = hashlib.sha256(content).hexdigest()
        (self.root / "wav").mkdir()
        (self.root / "wav/B.WAV").write_bytes(content)
        self.cards = [{"item": i, "arm": a, "cell": "Z7", "seed": 1, "file": a + ".WAV", "frames": 10,
                       "sha256": self.digest} for i, a in enumerate("AB")]
        self.blocks = [{"item": i, "label": a + "Z7_1", "file": a + ".WAV", "route": "usb",
                        "uac_play_file_frames": 10, "uac_play_sent_frames": 10, "uac_play_crc32_l": 123,
                        "uac_play_crc32_r": 123, "end_cause": 1, "engine_deadline_misses": 0,
                        "uac_play_missed_intervals": 0, "underruns": 0, "player_error": 0, "engine_error": 0,
                        "result": "done", "pcm_drained": 1, "uac_play_stream_bits": 16, "uac_play_stream_channels": 2}
                       for i, a in enumerate("AB")]
        self.rows = [{"item": i, "file": a + ".WAV", "seed": 1, "label": a + "Z7_1", "exact": "True",
                      "block_ok": "True", "missed": 0, "bit_errors": 0, "bytes": 4} for i, a in enumerate("AB")]
        self.info = {"fw_commit": "a" * 40, "fw_dirty": 0, "source_manifest_sha256": "b" * 64, "sample_rate_hz": 48000}
        self.json("cards.json", self.cards)
        self.json("expected.json", {"items": self.blocks})
        self.json("jobs.json", [{"output": "B.WAV", "cell": "Z7", "seed": 1, "frames": 10, "host_wav_sha256": self.digest}])
        self.snapshot = {"phase": 8, "error": "ok", "wav_sha256": self.digest, "output_frames": 10, "seed": 1, "output": "B.WAV"}
        self.prep = {"output": "B.WAV", "cell": "Z7", "seed": 1, "output_frames": 10, "rc": 0,
                     "complete": True, "phase": 8, "wav_sha256": self.digest, "snapshot": self.snapshot}
        self.jsonl("prepare.jsonl", [self.prep])
        self.jsonl("journal/B.WAV.jsonl", [{"response": {"prepare": self.snapshot}}])
        self.write_run()

    def json(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def jsonl(self, relative, rows):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def write_run(self):
        self.jsonl("first/blocks.jsonl", [{"block": b} for b in self.blocks])
        self.jsonl("first/usb-before.jsonl", [{"record": "identity", "info": self.info}])
        self.jsonl("first/usb-after.jsonl", [{"record": "identity", "info": self.info}])
        self.write_scores()

    def write_scores(self):
        with (self.root / "first/items.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.rows[0].keys())
            writer.writeheader()
            writer.writerows(self.rows)
        count = sum(r["exact"] == "True" for r in self.rows)
        (self.root / "first/SCORE.txt").write_text(f"exact payload per item: {count}/2\n", encoding="utf-8")

    def audit(self):
        return audit(self.spec, Evidence(self.root))

    def run_cli(self, name="result"):
        path = self.base / "spec.json"
        path.write_text(json.dumps(self.spec), encoding="utf-8")
        return cli.main(["--spec", str(path), "--evidence-root", str(self.root), "--out", str(self.base / name)])

    def test_cli_success_keeps_hashes_and_provenance(self):
        self.assertEqual(self.run_cli(), 0)
        result = json.loads((self.base / "result/summary.json").read_text())
        hashes = json.loads((self.base / "result/evidence-sha256.json").read_text())
        self.assertEqual(result["totals"], {"A": {"exact": 1, "n": 1}, "B": {"exact": 1, "n": 1}})
        self.assertEqual(hashes["wav/B.WAV"], self.digest)
        self.assertEqual(result["runs"][0]["provenance"]["board_before"], self.info)
        self.assertTrue(result["audit"]["tool_sha256"])
        self.assertTrue(result["warnings"])

    def test_payload_failure_is_not_evidence_failure_and_gates_are_explicit(self):
        self.rows[1].update(exact="False", bit_errors=3)
        self.write_scores()
        self.spec["gates"] = {"mode": "record", "min_exact": {"B:Z7": 1}}
        result = self.audit()
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["persistent_failures"], ["BZ7_1"])
        self.assertEqual(len(result["gate_failures"]), 1)
        self.spec["gates"]["mode"] = "enforce"
        self.assertEqual(self.run_cli(), 1)

    def test_missing_duplicate_and_unknown_items_rejected(self):
        for rows in ([self.rows[0]], self.rows + [self.rows[0]], [self.rows[0], dict(self.rows[1], item=99)]):
            with self.subTest(rows=rows):
                self.rows = rows
                self.write_scores()
                with self.assertRaises(EvidenceError):
                    self.audit()

    def test_crc_and_underrun_fail_with_retained_report(self):
        self.blocks[0].update(uac_play_crc32_l=999, underruns=1)
        self.write_run()
        self.assertEqual(self.run_cli(), 1)
        result = json.loads((self.base / "result/summary.json").read_text())
        self.assertEqual(result["runs"][0]["valid_blocks"], 1)
        self.assertEqual(len(result["problems"]), 2)

    def test_hash_mismatch(self):
        (self.root / "wav/B.WAV").write_bytes(b"corrupt")
        result = self.audit()
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["preparation"]["matched"], 0)

    def test_score_contradiction(self):
        self.rows[0]["bit_errors"] = 2
        self.write_scores()
        self.assertEqual(self.audit()["outcome"], "failed")
        self.rows[0]["bit_errors"] = 0
        self.write_scores()
        (self.root / "first/SCORE.txt").write_text("exact payload per item: 1/2")
        self.assertEqual(self.audit()["outcome"], "failed")

    def test_changed_board_identity_and_unexpected_format(self):
        other = dict(self.info, fw_commit="c" * 40)
        self.jsonl("first/usb-after.jsonl", [{"record": "identity", "info": other}])
        self.assertEqual(self.audit()["outcome"], "failed")
        self.write_run()
        self.spec["format"]["usb_bits"] = 24
        self.assertEqual(self.audit()["outcome"], "failed")

    def test_duplicate_identity_is_invalid(self):
        self.jsonl("first/usb-before.jsonl", [{"record": "identity", "info": self.info}] * 2)
        with self.assertRaises(EvidenceError):
            self.audit()

    def test_a_clean_build_without_the_retired_source_digest_is_identified_by_its_commit(self):
        # The public firmware no longer reports the whole-source digest (waveform-generator df7c0ae).
        self.info = {k: v for k, v in self.info.items() if k != "source_manifest_sha256"}
        self.write_run()
        result = self.audit()
        self.assertEqual(result["outcome"], "passed")
        self.assertIn("identified by its commit (clean build)", markdown(result))

    def test_a_dirty_build_needs_its_source_digest_and_a_digest_must_be_well_formed(self):
        self.info = {k: v for k, v in dict(self.info, fw_dirty=1).items() if k != "source_manifest_sha256"}
        self.write_run()
        with self.assertRaisesRegex(EvidenceError, "dirty firmware build without a source digest"):
            self.audit()
        self.info = dict(self.info, source_manifest_sha256="not-a-digest")
        self.write_run()
        with self.assertRaisesRegex(EvidenceError, "source manifest digest"):
            self.audit()

    def test_incomplete_prepare_and_final_journal_disagree(self):
        self.prep["complete"] = False
        self.jsonl("prepare.jsonl", [self.prep])
        self.assertEqual(self.audit()["outcome"], "failed")
        self.prep["complete"] = True
        self.jsonl("prepare.jsonl", [self.prep])
        self.jsonl("journal/B.WAV.jsonl", [{"response": {"prepare": self.snapshot}},
                                           {"response": {"prepare": {"phase": 9}}}])
        self.assertEqual(self.audit()["outcome"], "failed")

    def test_repeat_checked_by_identity_not_position(self):
        job = {"output": "R.WAV", "cell": "Z7", "seed": 1, "frames": 10, "host_wav_sha256": self.digest}
        self.spec["preparation"].update(repeat_jobs="repeat.json", repeat_results="repeat.jsonl")
        self.json("repeat.json", [job])
        repeat = dict(self.prep, output="R.WAV", snapshot=dict(self.snapshot, output="R.WAV"))
        self.jsonl("repeat.jsonl", [repeat])
        self.assertEqual(self.audit()["preparation"]["matching_repeats"], 1)
        self.jsonl("repeat.jsonl", [dict(repeat, output="wrong.WAV")])
        with self.assertRaises(EvidenceError):
            self.audit()

    def test_raw_prepare_error_and_frames_cannot_hide_behind_matching_hash(self):
        for change in ({"error": "io_error"}, {"output_frames": 9}, {"seed": 2}, {"output": "OTHER.WAV"}):
            with self.subTest(change=change):
                self.jsonl("journal/B.WAV.jsonl", [{"response": {"prepare": dict(self.snapshot, **change)}}])
                self.assertEqual(self.audit()["outcome"], "failed")

    def test_repeat_snapshot_must_agree_with_top_level_and_original(self):
        self.spec["preparation"].update(repeat_jobs="repeat.json", repeat_results="repeat.jsonl")
        job = {"output": "R.WAV", "cell": "Z7", "seed": 1, "frames": 10, "host_wav_sha256": self.digest}
        self.json("repeat.json", [job])
        repeat = dict(self.prep, output="R.WAV", snapshot=dict(self.snapshot, output="R.WAV"))
        for change in ({"error": "io_error"}, {"phase": 9}, {"wav_sha256": "0" * 64}, {"output_frames": 9}):
            with self.subTest(change=change):
                self.jsonl("repeat.jsonl", [dict(repeat, snapshot=dict(repeat["snapshot"], **change))])
                self.assertEqual(self.audit()["outcome"], "failed")
        self.json("repeat.json", [dict(job, frames=9)])
        self.jsonl("repeat.jsonl", [dict(repeat, output_frames=9, snapshot=dict(repeat["snapshot"], output_frames=9))])
        self.assertEqual(self.audit()["outcome"], "failed")

    def test_provided_binary_and_configuration_are_hashed(self):
        (self.root / "receiver.exe").write_bytes(b"fake binary")
        (self.root / "receiver.conf").write_text("configuration")
        self.spec["runs"][0].update(receiver_binary="receiver.exe", receiver_config="receiver.conf")
        result = self.audit()
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["runs"][0]["provenance"]["receiver_binary"]["sha256"], hashlib.sha256(b"fake binary").hexdigest())

    def test_malformed_or_missing_input_retains_invalid_summary(self):
        (self.root / "expected.json").write_text("bad json")
        self.assertEqual(self.run_cli(), 2)
        self.assertEqual(json.loads((self.base / "result/summary.json").read_text())["outcome"], "invalid_evidence")

    def test_existing_output_never_overwritten(self):
        output = self.base / "result"
        output.mkdir()
        (output / "summary.json").write_text("original")
        self.assertEqual(self.run_cli(), 2)
        self.assertEqual((output / "summary.json").read_text(), "original")

    def test_paths_cannot_escape_evidence_root(self):
        for path in ("../outside", "C:/outside", "/outside", "a\\b"):
            with self.subTest(path=path), self.assertRaises(EvidenceError):
                relative_path(self.root, path)

    def test_repeated_run_directory_cannot_inflate_sample_count(self):
        self.spec["runs"].append({"id": "alias", "directory": "first/."})
        with self.assertRaises(EvidenceError):
            self.audit()

    def test_boolean_is_not_a_valid_numeric_board_counter(self):
        self.blocks[0]["underruns"] = False
        self.write_run()
        with self.assertRaises(EvidenceError):
            self.audit()

    def test_card_frame_contract_checked(self):
        self.cards[0]["frames"] = 11
        self.json("cards.json", self.cards)
        with self.assertRaises(EvidenceError):
            self.audit()

    def test_missing_input_retains_invalid_summary(self):
        (self.root / "wav/B.WAV").unlink()
        self.assertEqual(self.run_cli(), 2)
        self.assertEqual(json.loads((self.base / "result/summary.json").read_text())["outcome"], "invalid_evidence")

    def test_unknown_gate_and_unpaired_seeds_rejected(self):
        self.spec["gates"] = {"mode": "enforce", "min_exact": {"B:no-such-cell": 0}}
        with self.assertRaises(EvidenceError):
            self.audit()
        del self.spec["gates"]
        self.cards[1]["seed"] = 2
        self.blocks[1]["label"] = "BZ7_2"
        self.json("cards.json", self.cards)
        self.json("expected.json", {"items": self.blocks})
        with self.assertRaises(EvidenceError):
            self.audit()

    def test_report_escapes_labels_and_does_not_claim_all_payloads_pass(self):
        self.spec["id"] = "name|with\nformatting"
        result = self.audit()
        rendered = markdown(result)
        self.assertIn("name\\|with formatting", rendered)
        self.assertIn("does not mean every payload decoded", rendered)


if __name__ == "__main__":
    unittest.main()
