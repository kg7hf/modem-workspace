# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""The dwell yardstick: record and compare over hand-built battery reports (the real combined.json is evidence and stays out of Git; these have the same shape and field names)."""
from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/ci"))
sys.path.insert(0, str(ROOT / "tests/campaign"))
from types import SimpleNamespace
nightly = SimpleNamespace(post_commit_status=lambda *args: None)  # test-only hook; never used by offline code
import dwell_yardstick as dwells  # noqa: E402

CORE = "f" * 40


def result(mode="600L", engine="siso", bit_errors=0, max_bad=0, ber=None, blocks=751, status="passed", eom=True, memory=1000.0, wall=100.0, warnings=(), failed=(), lock=0):
    bits = 2160000
    adaptive = engine == "adaptive"
    checks = {"audio_quality": True, "complete_payload": True, "decoder_completed": True, "engine": True, "mode": True, "peak_memory_reported": True,
              "eom": True} if not adaptive else {"all_stream_blocks": True, "all_stream_bytes": True, "audio_quality": True, "backstop_not_reached": True, "complete_payload": True,
                                                 "decoder_completed": True, "engine": True, "loss_of_lock": True, "max_bad_frames_review_limit": True, "mode": True, "peak_memory_reported": True}
    for name in failed:
        checks[name] = False
    return {"schema": "continuous-dwells.result/1", "mode": mode, "engine": engine, "status": status, "checks": checks, "exact": bit_errors == 0 and eom, "eom": eom, "bit_errors": bit_errors,
            "compared_bits": bits, "ber": bit_errors / bits if ber is None else ber, "ber_informational": adaptive, "stream_summary": {"max_bad_frames": str(max_bad), "loss_of_lock": str(lock)},
            "burst_summary": {"stream_blocks": str(blocks), "stream_eom_found": "1"}, "peak_memory_mib": memory, "wall_seconds": wall, "input_audio_seconds": 3610.6,
            "warnings": list(warnings), "catalog_sha256": "c" * 64, "decoder_sha256": "d" * 64, "adaptive_max_bad_frames": 95}


def report(results=None, status="passed", problems=()):
    results = [result("600L", "siso"), result("2400L", "adaptive", bit_errors=50807, max_bad=7, ber=0.00588), result("75L", "adaptive")] if results is None else results
    return {"schema": "distributed-battery.report/1", "status": status, "core_sha": CORE, "terminal_sha": "e" * 40, "problems": list(problems),
            "continuous": {"results": results, "pooled": {"by_mode_engine": {}}}}


class RecordTests(unittest.TestCase):
    def test_the_reference_has_one_compact_row_per_dwell_keyed_mode_engine(self):
        reference = dwells.record(report())
        self.assertEqual(reference["schema"], dwells.SCHEMA)
        self.assertEqual((reference["core_sha"], reference["catalog_sha256"], reference["decoder_sha256"]), (CORE, "c" * 64, "d" * 64))
        self.assertEqual(list(reference["rows"]), ["2400L:adaptive", "600L:siso", "75L:adaptive"])
        row = reference["rows"]["2400L:adaptive"]
        self.assertEqual((row["bit_errors"], row["max_bad_frames"], row["stream_blocks"], row["ber_informational"], row["exact"]), (50807, 7, 751, True, False))
        self.assertTrue(all(row["checks"].values()))
        self.assertEqual(json.loads(json.dumps(reference)), reference)                          # plain JSON

    def test_a_reference_is_recorded_from_a_run_that_passed_and_never_from_a_duplicate_dwell(self):
        failing = report([result("600L", "siso", bit_errors=3, failed=("ber_at_most_1e-5",), status="failed")], status="failed", problems=["x: continuous dwell failed or needs review"])
        with self.assertRaisesRegex(dwells.ReportError, "passed"):
            dwells.record(failing)
        self.assertIn("600L:siso", dwells.record(failing, allow_failing=True)["rows"])
        with self.assertRaisesRegex(dwells.ReportError, "twice"):
            dwells.record(report([result("600L", "siso"), result("600L", "siso")]))
        with self.assertRaisesRegex(dwells.ReportError, "no continuous"):
            dwells.record({"schema": "distributed-battery.report/1", "core_sha": CORE, "status": "passed"})


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.reference = dwells.record(report())

    def compare(self, results, **kw):
        return dwells.compare(report(results, **{k: kw.pop(k) for k in ("status", "problems") if k in kw}), self.reference, **kw)

    def baseline(self):
        return [result("600L", "siso"), result("2400L", "adaptive", bit_errors=50807, max_bad=7, ber=0.00588), result("75L", "adaptive")]

    def test_the_recorded_run_against_itself_is_ok(self):
        outcome = self.compare(self.baseline())
        self.assertEqual((outcome["state"], outcome["headline"]), ("success", "OK: 3 dwells = record"))

    def test_a_siso_dwell_exact_in_the_record_has_zero_tolerance(self):
        for broken in (result("600L", "siso", bit_errors=1), result("600L", "siso", eom=False), result("600L", "siso", failed=("complete_payload",), status="failed")):
            outcome = self.compare([broken, *self.baseline()[1:]])
            self.assertEqual(outcome["state"], "failure", broken)
            self.assertTrue(outcome["headline"].startswith("WORSE: 1 dwells, e.g. 600L:siso"), outcome["headline"])

    def test_a_siso_dwell_with_errors_in_the_record_may_not_get_worse_and_may_get_better(self):
        reference = copy.deepcopy(self.reference)
        reference["rows"]["600L:siso"].update(bit_errors=5, exact=False)
        worse = dwells.compare(report([result("600L", "siso", bit_errors=6), *self.baseline()[1:]]), reference)
        same = dwells.compare(report([result("600L", "siso", bit_errors=5), *self.baseline()[1:]]), reference)
        better = dwells.compare(report([result("600L", "siso", bit_errors=2), *self.baseline()[1:]]), reference)
        self.assertEqual((worse["state"], same["state"], better["state"]), ("failure", "success", "success"))
        self.assertEqual(len(better["better"]), 1)

    def test_adaptive_ber_is_informational_and_bad_frames_may_rise_by_ten(self):
        far_worse_ber = result("2400L", "adaptive", bit_errors=500000, max_bad=7, ber=0.4)
        outcome = self.compare([self.baseline()[0], far_worse_ber, self.baseline()[2]])
        self.assertEqual(outcome["state"], "success")
        self.assertTrue(any("informational for adaptive" in note for note in outcome["notes"]))
        edge = self.compare([self.baseline()[0], result("2400L", "adaptive", bit_errors=50807, max_bad=17, ber=0.00588), self.baseline()[2]])
        over = self.compare([self.baseline()[0], result("2400L", "adaptive", bit_errors=50807, max_bad=18, ber=0.00588), self.baseline()[2]])
        self.assertEqual((edge["state"], over["state"]), ("success", "failure"))
        self.assertIn("max bad frames 7 -> 18", over["headline"])

    def test_a_failed_runbook_check_or_a_short_stream_is_worse_for_adaptive(self):
        for broken in (result("75L", "adaptive", failed=("loss_of_lock",), status="failed", lock=1), result("75L", "adaptive", blocks=700)):
            outcome = self.compare([*self.baseline()[:2], broken])
            self.assertEqual(outcome["state"], "failure", broken)
            self.assertIn("75L:adaptive", outcome["headline"])

    def test_memory_wall_time_and_new_warnings_are_notes_only(self):
        outcome = self.compare([result("600L", "siso", memory=1300.0, wall=250.0), result("2400L", "adaptive", bit_errors=50807, max_bad=7, ber=0.00588, warnings=["max_bad_frames exceeds 59"]),
                                self.baseline()[2]])
        self.assertEqual(outcome["state"], "success")
        notes = " | ".join(outcome["notes"])
        self.assertIn("peak memory 1000 -> 1300 MiB", notes)
        self.assertIn("wall 100 -> 250 s", notes)
        self.assertIn("new review warning", notes)
        quiet = self.compare([result("600L", "siso", memory=1200.0, wall=190.0), *self.baseline()[1:]])
        self.assertEqual(quiet["notes"], [])                                                       # inside 125 % and 200 %

    def test_a_subset_run_is_judged_on_what_ran_unless_the_whole_set_is_required(self):
        subset = self.compare([self.baseline()[0]])
        self.assertEqual((subset["state"], subset["headline"]), ("success", "OK: 1 dwells = record"))
        self.assertIn("not run this time: 2400L:adaptive, 75L:adaptive", subset["notes"])
        full = self.compare([self.baseline()[0]], complete=True)
        self.assertEqual(full["state"], "error")
        self.assertIn("dwells missing from the run: 2400L:adaptive, 75L:adaptive", full["headline"])

    def test_a_dwell_without_a_record_is_a_note_and_a_run_with_nothing_recorded_is_an_error(self):
        outcome = self.compare([*self.baseline(), result("300L", "siso")])
        self.assertEqual(outcome["state"], "success")
        self.assertTrue(any("no record for 300L:siso" in note for note in outcome["notes"]))
        nothing = self.compare([result("300L", "siso")])
        self.assertEqual((nothing["state"], nothing["headline"]), ("error", "NOT MEASURED: no dwell of the run is in the record"))

    def test_a_battery_that_did_not_complete_is_not_measured_but_a_failed_dwell_is_judged(self):
        stray = self.compare(self.baseline(), status="failed", problems=["backup-dev-hour-600L-siso: missing result"])
        self.assertEqual(stray["state"], "error")
        self.assertTrue(stray["headline"].startswith("NOT MEASURED: the battery did not complete"))
        failed_dwell = self.compare([result("600L", "siso", bit_errors=2, failed=("ber_at_most_1e-5",), status="failed"), *self.baseline()[1:]], status="failed",
                                    problems=["backup-dev-hour-600L-siso: continuous dwell failed or needs review"])
        self.assertEqual(failed_dwell["state"], "failure")

    def test_an_unreadable_reference_or_report_is_refused(self):
        with self.assertRaisesRegex(dwells.ReportError, "continuous-dwells.yardstick"):
            dwells.compare(report(), {"schema": "other", "rows": {}})
        with self.assertRaisesRegex(dwells.ReportError, "no continuous"):
            dwells.compare({"schema": "distributed-battery.report/1", "core_sha": CORE}, self.reference)

    def test_the_summary_table_shows_both_values_and_the_verdict(self):
        text = dwells.summary_markdown(self.compare([result("600L", "siso", bit_errors=1), *self.baseline()[1:]]))
        self.assertIn("# Dwells: WORSE", text)
        self.assertIn("| 600L:siso | passed | 0/1 |", text)
        self.assertIn("1 bit errors in a dwell that was exact in the record", text)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.reference = self.dir / "yardstick.json"
        self.reference.write_text(json.dumps(dwells.record(report())), encoding="utf-8")
        self.summary = self.dir / "summary.md"
        self.posts: list[tuple] = []

    def run_compare(self, battery, *extra):
        path = self.dir / "combined.json"
        if battery is not None:
            path.write_text(json.dumps(battery), encoding="utf-8")
        argv = ["compare", "--report", str(path), "--yardstick", str(self.reference), "--out", str(self.dir / "out"), "--step-summary", str(self.summary), *extra]
        stderr = io.StringIO()
        with patch.object(nightly, "post_commit_status", lambda *args: self.posts.append(args)), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            return dwells.main(argv), stderr.getvalue()


    def test_nothing_is_posted_without_the_flag(self):
        code, _ = self.run_compare(report())
        self.assertEqual((code, self.posts), (0, []))



class CompleteWhenAllSelectedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.reference = self.dir / "yardstick.json"
        self.reference.write_text(json.dumps(dwells.record(report())), encoding="utf-8")

    def run_compare(self, battery, *extra):
        path = self.dir / "combined.json"
        path.write_text(json.dumps(battery), encoding="utf-8")
        argv = ["compare", "--report", str(path), "--yardstick", str(self.reference), "--out", str(self.dir / "out"), *extra]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = dwells.main(argv)
        comparison = self.dir / "out" / "comparison.json"
        return code, (json.loads(comparison.read_text(encoding="utf-8")) if comparison.exists() else None)

    def test_a_run_that_asked_for_every_recorded_dwell_must_have_every_one(self):
        partial = report([result("600L", "siso")])
        partial["continuous_selected"] = ["600L:siso", "2400L:adaptive", "75L:adaptive"]          # asked for all three, one came back
        code, comparison = self.run_compare(partial, "--complete-when-all-selected")
        self.assertEqual((code, comparison["state"]), (0, "error"))
        self.assertIn("dwells missing from the run", comparison["headline"])

    def test_a_subset_run_is_judged_on_what_it_asked_for(self):
        subset = report([result("600L", "siso")])
        subset["continuous_selected"] = ["600L:siso"]
        code, comparison = self.run_compare(subset, "--complete-when-all-selected")
        self.assertEqual((code, comparison["state"], comparison["headline"]), (0, "success", "OK: 1 dwells = record"))


class RecordFileTests(unittest.TestCase):
    """The checked-in reference: every dwell of the retained catalog, accepted, and tied to the catalog it was recorded against."""

    def setUp(self):
        self.reference = json.loads((ROOT / "tests/continuous/dwell-yardstick.json").read_text(encoding="utf-8"))
        self.catalog_path = ROOT / "tests/continuous/retained-hour-v1.json"

    def test_it_is_the_reference_schema_and_ties_to_the_catalog_by_hash(self):
        import hashlib
        self.assertEqual(self.reference["schema"], dwells.SCHEMA)
        self.assertEqual(self.reference["catalog_sha256"], hashlib.sha256(self.catalog_path.read_bytes()).hexdigest())      # a changed catalog means the record has to be taken again
        self.assertRegex(self.reference["core_sha"], r"^[0-9a-f]{40}$")
        self.assertRegex(self.reference["decoder_sha256"], r"^[0-9a-f]{64}$")

    def test_it_has_every_dwell_of_continuous_all_and_every_one_passed(self):
        modes = list(json.loads(self.catalog_path.read_text(encoding="utf-8"))["cases"])
        expected = {f"{mode}:{engine}" for mode in modes for engine in ("adaptive", "siso") if mode != "75L" or engine == "adaptive"}       # no 75L:siso job
        self.assertEqual(set(self.reference["rows"]), expected)
        self.assertEqual(len(expected), 11)
        for key, row in self.reference["rows"].items():
            self.assertEqual((row["status"], row["stream_blocks"], row["eom"]), ("passed", 751, True), key)
            self.assertTrue(all(row["checks"].values()), key)
            if row["engine"] == "siso":
                self.assertEqual((row["bit_errors"], row["exact"]), (0, True), key)                       # the zero-tolerance rows
            else:
                self.assertLessEqual(row["max_bad_frames"], 95, key)

    def test_the_reference_compared_with_itself_is_ok_with_every_dwell_required(self):
        rows = self.reference["rows"].values()
        results = [result(r["mode"], r["engine"], bit_errors=r["bit_errors"], max_bad=r["max_bad_frames"], ber=r["ber"], memory=r["peak_memory_mib"], wall=r["wall_seconds"]) for r in rows]
        outcome = dwells.compare(report(results), self.reference, complete=True)
        self.assertEqual((outcome["state"], outcome["headline"]), ("success", "OK: 11 dwells = record"))


class LaneTests(unittest.TestCase):
    def test_a_dwell_job_is_red_unless_its_comparison_is_a_success(self):
        """The nightly's dwell job: --red-unless-ok turns the comparison into the job's green or red; without it the command only reports (exit 0)."""
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            lane = temp / "combined.json"
            reference = temp / "reference.json"
            reference.write_text(json.dumps(dwells.record(report([result("600L", "siso")]))), encoding="utf-8")
            base = ["compare", "--report", str(lane), "--yardstick", str(reference), "--out", str(temp / "out")]
            lane.write_text(json.dumps(report([result("600L", "siso")])), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dwells.main(base + ["--red-unless-ok"]), 0)                   # equal to the record: green
                lane.write_text(json.dumps(report([result("600L", "siso", bit_errors=3)])), encoding="utf-8")
                self.assertEqual(dwells.main(base), 0)                                         # WORSE, reported only
                self.assertEqual(dwells.main(base + ["--red-unless-ok"]), 1)                   # the same, as a dwell job: red
            self.assertTrue(json.loads((temp / "out" / "comparison.json").read_text(encoding="utf-8"))["headline"].startswith("WORSE"))

    def test_a_record_is_taken_from_the_lane_reports_of_the_nightly_dwell_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            paths = []
            for index, one in enumerate((result("600L", "siso"), result("75L", "adaptive"))):
                paths.append(temp / f"lane{index}.json")
                paths[-1].write_text(json.dumps(report([one])), encoding="utf-8")
            argv = ["record", "--out", str(temp / "record.json")] + [arg for path in paths for arg in ("--report", str(path))]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dwells.main(argv), 0)
            self.assertEqual(list(json.loads((temp / "record.json").read_text(encoding="utf-8"))["rows"]), ["600L:siso", "75L:adaptive"])
            other = report([result("150L", "siso")])
            other["core_sha"] = "0" * 40
            with self.assertRaisesRegex(dwells.ReportError, "different revisions"):
                dwells.merge_reports([report([result("600L", "siso")]), other])



if __name__ == "__main__":
    unittest.main()
