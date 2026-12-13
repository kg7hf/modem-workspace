# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Unit tests for the gap-repair proof runner, the file-source smoke runner and their specs (tests/campaign/run_gap_repair.py, run_file_smoke.py, lib/inputs.py, gap-specs/*.json).

No modem, no hardware: a fake gapreplay driver (a Python script) prints the driver's result lines, so selection, parsing, accounting, refusal and re-parse paths are checked on any machine.
The specs are checked as data (schema, unique ids, pinned hashes, buffer-aligned cuts, the named no-relock set being a subset of the two smoke specs).

    python3 -m unittest discover -s tests -p 'test_campaign*.py' -v
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CAMPAIGN = Path(__file__).resolve().parent / "campaign"
sys.path.insert(0, str(CAMPAIGN))
sys.dont_write_bytecode = True

import compare_windowed  # noqa: E402
import make_tail_variants  # noqa: E402
import run_file_smoke  # noqa: E402
import run_gap_repair  # noqa: E402
import run_whole_burst  # noqa: E402
from lib import inputs  # noqa: E402

SPECS = CAMPAIGN / "gap-specs"

FAKE_DRIVER = r'''
import sys
args = sys.argv[1:]
get = lambda key: args[args.index(key) + 1]
label, turbo = get("--label"), get("--turbo")
if "--uncut-only" in args:
    errors = {"A": 0, "B": 0}.get(label[0], 0) if turbo == "1" else {"A": 10, "B": 0}.get(label[0], 0)
    print(f"{label},uncut,ok,eom=1,512,{errors},eom_err=0 turbo={turbo} turbo_decoded={turbo} wall_ms=100")
else:
    if label == "NORESULT" and turbo == "0":
        print(f"{label},search,fail,eom=0,0,0,no capture gap hypothesis decoded to EOM wall_ms=2000")
    elif turbo == "1":
        print(f"{label},search,ok,eom=1,512,0,resolved=1 fill=3100 probe=0.3 eom_err=0 candidate_decoded=1 runner_fill=0 runner_probe=inf runner_eom_err=0 runner_bytes=0 seeds=2 wall_ms=12000 turbo=1 turbo_decoded=1")
    else:
        errors = 300 if label == "FALSE" else 9
        print(f"{label},search,ok,eom=1,512,{errors},resolved=1 fill=3100 probe=0.5 eom_err=0 candidate_decoded=1 runner_fill=3150 runner_probe=0.6 runner_eom_err=0 runner_bytes=512 seeds=2 wall_ms=3000 turbo=0 turbo_decoded=0")
'''


class GapRepairRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.inputs = self.base / "inputs"
        self.inputs.mkdir()
        (self.inputs / "payload.bin").write_bytes(b"\x01" * 512)
        self.driver = self.base / "fake_driver.py"
        self.driver.write_text(FAKE_DRIVER, encoding="utf-8")
        self.cases = []
        for case_id in ("A1", "B1", "FALSE", "NORESULT"):
            wav = self.inputs / f"{case_id}.wav"
            wav.write_bytes(case_id.encode() * 100)
            self.cases.append({"id": case_id, "wav": wav.name, "wav_sha256": hashlib.sha256(wav.read_bytes()).hexdigest(), "cut": 216000, "removed": 3100, "declared": 3100, "seeds": [192, 3100]})
        self.spec = {"schema": "campaign.gap-repair.spec/1", "name": "fixture", "driver": [sys.executable, str(self.driver)], "inputs_dir": str(self.inputs),
                     "payload": {"path": "payload.bin", "sha256": hashlib.sha256(b"\x01" * 512).hexdigest()}, "payload_bytes": 512, "modes": [0, 1], "uncut": True, "cases": self.cases}
        self.spec_path = self.base / "spec.json"
        self.write_spec()
        self.out = self.base / "run"

    def write_spec(self):
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")

    def run_main(self, *extra):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return run_gap_repair.main(["--spec", str(self.spec_path), *extra])

    def summary(self, folder=None):
        return json.loads(((folder or self.out) / "summary.json").read_text(encoding="utf-8"))

    def test_run_accounts_both_modes_and_the_same_engine_ceiling(self):
        self.assertEqual(self.run_main("--out", str(self.out)), 0)
        summary = self.summary()
        self.assertEqual(summary["schema"], "gap-repair.summary/1")
        self.assertEqual(summary["cases"], 4)
        on, off = summary["per_mode"]["on"], summary["per_mode"]["off"]
        self.assertEqual((on["resolved"], on["exact"], on["false_resolves"]), (4, 4, []))
        self.assertEqual(off["no_result"], ["NORESULT"])                       # a search without a hypothesis is a result, not a failure
        self.assertEqual(off["resolved"], 3)
        self.assertEqual(off["false_resolves"], ["FALSE"])                      # 300 bit errors against an uncut ceiling of 0 is far above the 64-bit rule
        self.assertTrue((self.out / "logs" / "A1.search-on.txt").is_file())
        self.assertIn("| FALSE |", (self.out / "summary.md").read_text(encoding="utf-8"))

    def test_existing_output_is_never_overwritten(self):
        self.out.mkdir()
        (self.out / "sentinel").write_text("keep")
        self.assertEqual(self.run_main("--out", str(self.out)), 2)
        self.assertEqual((self.out / "sentinel").read_text(), "keep")

    def test_a_wrong_input_hash_stops_everything_before_any_decode(self):
        self.spec["cases"][1]["wav_sha256"] = "0" * 64
        self.write_spec()
        self.assertEqual(self.run_main("--out", str(self.out)), 2)
        self.assertFalse(self.out.exists())

    def test_unset_variable_and_wrong_schema_are_setup_errors(self):
        self.spec["inputs_dir"] = "$CAMPAIGN_INPUTS_THAT_IS_NOT_SET"
        self.write_spec()
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("CAMPAIGN_INPUTS_THAT_IS_NOT_SET", None)
            self.assertEqual(self.run_main("--out", str(self.out)), 2)
        self.spec["inputs_dir"] = str(self.inputs)
        self.spec["schema"] = "campaign.spec/1"
        self.write_spec()
        self.assertEqual(self.run_main("--out", str(self.out)), 2)

    def test_reparse_rebuilds_the_summary_from_the_saved_logs(self):
        self.assertEqual(self.run_main("--out", str(self.out)), 0)
        self.assertEqual(self.run_main("--reparse", str(self.out)), 0)
        self.assertEqual(self.summary(self.out / "reparsed")["per_mode"], self.summary()["per_mode"])
        self.assertEqual(self.run_main("--reparse", str(self.out)), 2)           # never overwrites the first reparse

    def test_parse_line_keeps_the_fail_message_and_wall_time(self):
        parsed = run_gap_repair.parse_line("X,search,fail,eom=0,0,0,no capture gap hypothesis decoded to EOM wall_ms=1900")
        self.assertEqual((parsed["status"], parsed["bit_errors"], parsed["seconds"]), ("fail", None, 1.9))
        ok = run_gap_repair.parse_line("X,search,ok,eom=1,512,17,resolved=0 fill=3050 runner_fill=3150 runner_bytes=512 wall_ms=2900 turbo=0 turbo_decoded=0")
        self.assertEqual((ok["bit_errors"], ok["resolved"], ok["fill"], ok["seconds"]), (17, "0", "3050", 2.9))
        self.assertIsNone(run_gap_repair.parse_line("noise"))


class WholeBurstAndComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        (self.base / "inputs").mkdir()
        (self.base / "inputs" / "payload.bin").write_bytes(b"\x02" * 512)
        (self.base / "driver.py").write_text(FAKE_DRIVER, encoding="utf-8")
        cases = []
        for case_id in ("A1", "B1"):
            wav = self.base / "inputs" / f"{case_id}.wav"
            wav.write_bytes(case_id.encode() * 50)
            cases.append({"id": case_id, "wav": wav.name, "wav_sha256": hashlib.sha256(wav.read_bytes()).hexdigest()})
        self.spec = {"schema": "campaign.whole-burst.spec/1", "name": "fixture-whole", "driver": [sys.executable, str(self.base / "driver.py")], "inputs_dir": str(self.base / "inputs"),
                     "payload": {"path": "payload.bin", "sha256": hashlib.sha256(b"\x02" * 512).hexdigest()}, "payload_bytes": 512, "modes": [0, 1], "cases": cases}
        self.spec_path = self.base / "spec.json"
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")

    def test_whole_burst_run_counts_exact_payloads_per_engine(self):
        out = self.base / "run"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_whole_burst.main(["--spec", str(self.spec_path), "--out", str(out)]), 0)
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["schema"], "whole-burst.summary/1")
        self.assertEqual(summary["exact"], {"whole_off": 1, "whole_on": 2, "product_streaming": 0})       # the fake walk reads 10 bit errors on card A, the turbo none
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_whole_burst.main(["--spec", str(self.spec_path), "--out", str(out)]), 2)     # evidence is never overwritten

    def test_cards_the_terminal_alone_misses_are_listed(self):
        ok = {"status": "ok", "bit_errors": 0, "bytes": 512}
        bad = {"status": "ok", "bit_errors": 40, "bytes": 512}
        whole = {"S1": {"whole_on": ok}, "S2": {"whole_on": ok}, "S3": {"whole_on": bad}, "S4": {"whole_on": bad}}
        windowed = {"S1": {"exact": True}, "S2": {"exact": False}, "S3": {"exact": True}, "S4": {"exact": False}}
        classes = compare_windowed.compare(windowed, whole)
        self.assertEqual(classes, {"both_exact": ["S1"], "terminal_only_misses": ["S2"], "whole_only_misses": ["S3"], "both_miss": ["S4"]})
        with self.assertRaises(KeyError):
            compare_windowed.compare({"S1": {"exact": True}}, whole)


class InputsTests(unittest.TestCase):
    def test_expand_refuses_an_unset_variable(self):
        with mock.patch.dict(os.environ, {"CAMPAIGN_FIXTURE_SET": "/x"}):
            self.assertEqual(inputs.expand("$CAMPAIGN_FIXTURE_SET/y").replace("\\", "/"), "/x/y")
        os.environ.pop("CAMPAIGN_FIXTURE_UNSET", None)
        with self.assertRaises(inputs.InputError):
            inputs.expand("$CAMPAIGN_FIXTURE_UNSET/y")

    def test_stored_input_checks_existence_and_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "a.bin").write_bytes(b"abc")
            good = hashlib.sha256(b"abc").hexdigest()
            self.assertEqual(inputs.stored_input(folder, "a.bin", good, "a").name, "a.bin")
            self.assertEqual(inputs.stored_input(folder, "a.bin", None, "a").name, "a.bin")     # unpinned is allowed, pinned must match
            with self.assertRaises(inputs.InputError):
                inputs.stored_input(folder, "a.bin", "1" * 64, "a")
            with self.assertRaises(inputs.InputError):
                inputs.stored_input(folder, "missing.bin", None, "a")


class FileSmokeTests(unittest.TestCase):
    def test_classification_of_the_host_gap_lines(self):
        classify = run_file_smoke.classify
        self.assertEqual(classify([]), "no_gap_logged")
        self.assertEqual(classify(["host: PC audio capture stall #1", "STW_GAP candidate fill=3000 samples, payload=512 bytes, probe_error=0.3680"]), "repaired")
        self.assertEqual(classify(["host: PC audio capture stall #1", "STW_GAP candidate rejected: status=ok resolved=0", "STW_GAP candidate validation inconclusive; speculative turbo suffix withheld"]), "rejected")
        self.assertEqual(classify(["host: PC audio capture stall #1", "host: live receiver ended without EOM after a PC audio stall; check post-decode repair status"]), "no_relock")
        self.assertEqual(classify(["STW_GAP no relock after the gap; searching the capture from a spread of sizes"]), "no_relock")
        self.assertEqual(classify(["host: PC audio something else"]), "other")

    def test_gap_lines_are_picked_from_a_host_log(self):
        text = "MODEM READY\nSTW_DUAL t=1 second receiver paired\nhost: PC audio capture stall #1 at 22:48:54\nSTW_END t=1\nSTW_GAP candidate fill=3000\n>> STATUS:RX:NO DCD\n"
        self.assertEqual([line[:8] for line in run_file_smoke.gap_lines_of(text)], ["host: PC", "STW_GAP "])

    def test_byte_errors_count_mismatches_and_missing_or_extra_bytes(self):
        self.assertEqual(run_file_smoke.byte_errors(b"abcd", b"abcd"), 0)
        self.assertEqual(run_file_smoke.byte_errors(b"abXd", b"abcd"), 1)
        self.assertEqual(run_file_smoke.byte_errors(b"", b"abcd"), 4)
        self.assertEqual(run_file_smoke.byte_errors(b"abcdXX", b"abcd"), 2)

    def test_builds_come_from_the_spec_and_can_be_extended_or_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "a.exe", Path(folder) / "b.exe"
            first.write_bytes(b"x")
            second.write_bytes(b"y")
            spec = {"builds": [{"id": "main", "host_exe": str(first)}]}
            self.assertEqual([b["id"] for b in run_file_smoke.parse_builds(spec, [])], ["main"])
            self.assertEqual([b["id"] for b in run_file_smoke.parse_builds(spec, [f"new={second}"])], ["main", "new"])
            self.assertEqual(run_file_smoke.parse_builds(spec, [f"main={second}"])[0]["host_exe"], str(second))
            with self.assertRaises(inputs.InputError):
                run_file_smoke.parse_builds({"builds": []}, [])
            with self.assertRaises(inputs.InputError):
                run_file_smoke.parse_builds(spec, [f"bad={Path(folder) / 'none.exe'}"])
            with self.assertRaises(inputs.InputError):
                run_file_smoke.parse_builds(spec, ["no-equals-sign"])

    def test_a_setup_error_is_exit_2_on_every_platform(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()):
            spec = Path(folder) / "spec.json"
            spec.write_text(json.dumps({"schema": "campaign.file-smoke.spec/1", "name": "x", "builds": [], "cases": []}), encoding="utf-8")
            self.assertEqual(run_file_smoke.main(["--spec", str(spec), "--out", str(Path(folder) / "out")]), 2)


class WatchAndTailTests(unittest.TestCase):
    def test_the_watch_levels_are_read_in_both_log_formats(self):
        known = run_file_smoke.watch_details("\n".join([
            "STW_END t=4842 ms blocks=6 eom=0 armed=1 second=0",
            "STW_GAP no relock after the gap: watching for the transmission's end (line 0.0012, burst 0.00463, threshold 0.000232)",
            "STW_GAP no relock: the transmission ended 4.00 s after the release; repairing the whole burst"]))
        self.assertEqual((known["release_ms"], known["end_after_release_s"], known["line"], known["burst"], known["threshold"]), (4842, 4.0, "0.0012", 0.00463, 0.000232))
        newer = run_file_smoke.watch_details("STW_GAP no relock: the transmission ended 2.75 s after the release; repairing the whole burst, the capture to 9.58 s")
        self.assertEqual((newer["end_after_release_s"], newer["capture_to_s"]), (2.75, 9.58))
        self.assertIsNone(known["capture_to_s"])
        unknown = run_file_smoke.watch_details("STW_GAP no relock after the gap: watching for the transmission's end (line 0 unknown, burst 0.005, threshold 0.00177)")
        self.assertEqual((unknown["line"], unknown["threshold"], unknown["end_after_release_s"]), ("0 unknown", 0.00177, None))
        gave_up = run_file_smoke.watch_details("STW_GAP no end found within 120 s")
        self.assertTrue(gave_up["no_end_found"])
        gap = "\n".join(["host: PC audio capture stall #1", "STW_GAP no relock after the gap: watching", "STW_GAP no end found within 120 s"])
        self.assertEqual(run_file_smoke.classify(run_file_smoke.gap_lines_of(gap)), "no_end_found")

    def test_tail_noise_is_deterministic_and_keeps_the_level(self):
        rng = random.Random(7)
        tail = [int(rng.gauss(0, 3000)) for _ in range(40000)]
        first = make_tail_variants.extend_noise(tail, 2.0, seed=5)
        self.assertEqual(first, make_tail_variants.extend_noise(tail, 2.0, seed=5))
        self.assertNotEqual(first, make_tail_variants.extend_noise(tail, 2.0, seed=6))
        self.assertEqual(len(first), 96000)
        self.assertAlmostEqual(make_tail_variants.rms(first) / make_tail_variants.rms(tail), 1.0, delta=0.03)

    def test_a_render_without_noise_after_the_burst_cannot_be_extended(self):
        with self.assertRaises(inputs.InputError):
            make_tail_variants.noise_tail([1] * 480000, burst_end_s=9.99)


class SpecFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(SPECS.glob("*.json"))}

    def test_the_named_specs_exist_with_their_schema(self):
        # The file-source smoke specs whose cards moved to the terminal's Catch2 system tests (modem-terminal tests/system/data) are retired:
        # lead-S60064, the 600S/600L cut and no-cut sets (20 and 100 cards), norelock, norelock-tail, windowed-misses, next-burst-nocut.
        self.assertEqual(sorted(self.specs), ["gap-repair-d1b0caf-replica", "gap-repair-s20", "gap-smoke-next-burst", "whole-burst-600L-100", "whole-burst-600S-100"])
        for name, spec in self.specs.items():
            self.assertEqual(spec["name"], name)
            self.assertEqual(spec["schema"], "campaign.gap-repair.spec/1" if name.startswith("gap-repair") else "campaign.whole-burst.spec/1" if name.startswith("whole-burst")
                             else "campaign.file-smoke.spec/1")
            self.assertIn(spec["gates_mode"] if "gates_mode" in spec else "record", ("record",))     # no accuracy gate has been qualified yet
            self.assertTrue(spec["validation"])

    def test_every_case_is_unique_and_every_input_is_pinned(self):
        for name, spec in self.specs.items():
            ids = [case["id"] for case in spec["cases"]]
            self.assertEqual(len(ids), len(set(ids)), name)
            for case in spec["cases"]:
                self.assertRegex(case["wav_sha256"], r"^[0-9a-f]{64}$", f"{name} {case['id']}")
                payloads = [message["payload"] for message in case["messages"]] if "messages" in case else [case.get("payload", spec.get("payload"))]
                for payload in payloads:
                    self.assertRegex(payload["sha256"], r"^[0-9a-f]{64}$", f"{name} {case['id']} payload")

    def test_the_next_burst_spec_has_three_gaps_and_two_scored_messages_per_capture(self):
        cases = self.specs["gap-smoke-next-burst"]["cases"]
        self.assertEqual([case["gap_seconds"] for case in cases], [1.0, 10.0, 90.0])
        for case in cases:
            self.assertEqual([message["id"] for message in case["messages"]], ["A", "B"])
            self.assertEqual((case["cut_at"] % 480, case["cut_frames"], case["report_frames"]), (0, 3100, 192))
            self.assertAlmostEqual(case["seconds"], 2 * 8.8 + case["gap_seconds"] - 0.83, delta=0.05)      # both renders plus the gap, less the 0.83 s tail A carries after its end
        self.assertEqual({message["card"] for case in cases for message in case["messages"]}, {"S60013", "S60001"})

    def test_the_whole_burst_specs_are_the_hundred_card_samples_of_each_rate(self):
        for rate, prefix in (("600S", "S"), ("600L", "L")):
            cases = self.specs[f"whole-burst-{rate}-100"]["cases"]
            self.assertEqual(len(cases), 100)
            self.assertTrue(all(case["id"].startswith(prefix) for case in cases))

    def test_no_machine_specific_path_is_stored_in_a_spec(self):
        for path in SPECS.glob("*.json"):
            self.assertIsNone(re.search(r"[A-Za-z]:[\\/]", path.read_text(encoding="utf-8")), path.name)


if __name__ == "__main__":
    unittest.main()
