# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Regression coverage for the equalizer-compare report (parsing the decoder logs, the outcome classes, the paired counts), with synthetic logs."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent / "campaign"))
import eq_compare_report as report

RX_LOG = """capture=x.wav samples=739200 peak=-3.2_dBFS clipped_samples=0 bursts=1
burst=0 start=0.000 timing=fractional phase=14 timing_correction=-0.04198 correlation=0.7368 frequency_offset_hz=-2.06 preamble_symbol=4 detected_segment=484 countdown=22 mode=300/long
  delay_spread_symbols=12
  anchor_precursor_lag=0 anchor_precursor_fraction=0.000 anchor_precursor_candidates=0 anchor_precursor_segments=23 anchor_walk_segments=0 anchor_walk_rejected=0:0:0:0 anchor_reanchored=1 anchor_reanchored_lag=12
  equalizer_engine=cir anchor=earliest
  block=0 probe_error=0.7720
  block=0 reference_symbol_errors=100/11520
  reference_symbol_error_profile=447/720,527/720
  block=1 reference_symbol_errors=60/11520
  exact_payload=no expected_bytes=256 received_bytes=256 byte_mismatches=92 bit_errors=371 compared_bits=2048 payload_ber=1.812e-01
"""
PRODUCT_LOG = """burst=0 start=0.002 timing=streaming correlation=0.8728 mode=300/long
  delay_spread_symbols=6
  stream_geometry feedforward_taps=24 cursor=8 block_limit=23 transmitted_symbols=11520 information_bits=1440
  turbo_iteration=1 block=0 reference_symbol_errors=7198/11520
  block=0 reference_symbol_errors=2990/11520
  stream_release=none stream_faults=0 stream_eom_found=1 stream_blocks=2 stream_bytes=256 stream_bit_errors=7 stream_exact=0
  exact_payload=yes expected_bytes=256 received_bytes=256 bit_errors=0 compared_bits=2048
"""


class ParseTests(unittest.TestCase):
    def test_rx_log_fields(self):
        p = report.parse_log(RX_LOG)
        self.assertEqual((p["mode"], p["delay_spread"], p["correlation"]), ("300/long", 12, 0.7368))
        self.assertEqual((p["symbol_errors"], p["symbols"], p["blocks"]), (160, 23040, 2))
        self.assertEqual((p["engine"], p["anchor"], p["reanchored"], p["reanchored_lag"]), ("cir", "earliest", 1, 12))
        self.assertEqual(report.geometry(12), "long")
        self.assertEqual(report.geometry(6), "short")

    def test_adopted_iterative_passes_and_the_anchor_override_are_read(self):
        text = RX_LOG + "  block=0 iterative_pass=1 disagreements=8151->8009\n  block=0 iterative_pass=2 disagreements=8009->7989\n  anchor_minimum_override=3\n"
        p = report.parse_log(text)
        self.assertEqual((p["iterative_passes"], p["anchor_minimum_override"]), (2, 3))
        self.assertEqual(p["blocks"], 2)                                      # the iterative_pass lines are not final block lines
        self.assertEqual(report.parse_log(RX_LOG)["iterative_passes"], 0)

    def test_arm_order_puts_known_arms_first_and_keeps_new_ones(self):
        self.assertEqual(report.arm_order({"adaptive-iteroff", "cir", "adaptive", "product"}), ["adaptive", "cir", "product", "adaptive-iteroff"])
        self.assertTrue(report.is_rx_arm("adaptive-min3"))
        self.assertFalse(report.is_rx_arm("product-stream"))

    def test_product_log_counts_only_final_blocks_and_reads_the_stream_result(self):
        p = report.parse_log(PRODUCT_LOG)
        self.assertEqual((p["symbol_errors"], p["symbols"]), (2990, 11520))      # the turbo-iteration line is not a final block
        self.assertEqual((p["stream_exact"], p["stream_bit_errors"], p["stream_bytes"]), (False, 7, 256))
        self.assertEqual((p["feedforward_taps"], p["cursor"]), (24, 8))

    def test_acquisition_failure_is_not_an_equalizer_failure(self):
        record = {"bursts": 1, "mode_ok": False, "exact": False}
        self.assertEqual(report.outcome({"bursts": 0, "mode_ok": False, "exact": False}, report.parse_log("")), "not_acquired")
        self.assertEqual(report.outcome(record, report.parse_log("burst=0 start=0.000 acquisition=failed\n")), "not_acquired")
        self.assertEqual(report.outcome(record, report.parse_log("burst=0 correlation=0.5 mode=unrecognized\n")), "mode_unrecognized")
        self.assertEqual(report.outcome(record, report.parse_log("burst=0 correlation=0.5 mode=600/long\n")), "mode_wrong")
        good = {"bursts": 1, "mode_ok": True, "exact": False}
        self.assertEqual(report.outcome(good, report.parse_log("burst=0 mode=300/long\n  decode=failed reason=x\n")), "decode_error")
        self.assertEqual(report.outcome(good, report.parse_log("burst=0 mode=300/long\n")), "not_exact")
        self.assertEqual(report.outcome(dict(good, exact=True), report.parse_log("burst=0 mode=300/long\n")), "exact")


class PairedTests(unittest.TestCase):
    def test_sign_test(self):
        self.assertEqual(report.sign_test(0, 0), 1.0)
        self.assertAlmostEqual(report.sign_test(5, 0), 2 / 32)
        self.assertEqual(report.sign_test(3, 3), 1.0)

    def test_discordant_counts_and_acquisition_split(self):
        def row(seed, arm, exact, outcome):
            return {"cell": "300L-1", "seed": seed, "arm": arm, "exact": exact, "outcome": outcome}
        rows = [row(1, "adaptive", True, "exact"), row(1, "cir", False, "not_exact"),
                row(2, "adaptive", True, "exact"), row(2, "cir", True, "exact"),
                row(3, "adaptive", False, "not_acquired"), row(3, "cir", False, "not_acquired"),
                row(4, "adaptive", False, "not_exact"), row(4, "cir", True, "exact")]
        entry = report.paired(rows, [("adaptive", "cir")])["300L-1"]["adaptive|cir"]
        self.assertEqual((entry["both"], entry["a_only"], entry["b_only"], entry["neither"]), (1, 1, 1, 1))
        self.assertEqual((entry["acquired_both"], entry["a_only_acq"], entry["b_only_acq"]), (3, 1, 1))

    def test_a_run_directory_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / "logs").mkdir()
            records = []
            for decoder, text, exact in (("cir", RX_LOG, False), ("genie-cir", RX_LOG, True), ("product", PRODUCT_LOG, True)):
                records.append({"decoder": decoder, "cell": "300L-1", "seed": 7, "exact": exact, "bit_errors": 0 if exact else 371, "compared_bits": 2048, "bursts": 1,
                                "mode_ok": True, "render_sha256": "ab"})
                (run / "logs" / f"300L-1-7.{decoder}.log").write_text(text, encoding="utf-8")
            (run / "bursts.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            (run / "summary.json").write_text(json.dumps({"name": "t", "spec_sha256": "00", "tools": {}, "host": {}}), encoding="utf-8")
            self.assertEqual(report.main([str(run)]), 0)
            data = json.loads((run / "equalizer-compare-report.json").read_text(encoding="utf-8"))
            cir = data["cells"]["300L-1"]["cir"]
            self.assertEqual((cir["exact"], cir["not_exact"], cir["bit_errors"], cir["geometry_long"]), (0, 1, 371, 1))
            self.assertIn("product-stream", data["cells"]["300L-1"])
            self.assertEqual(data["pairs"]["300L-1"]["cir|genie-cir"]["b_only"], 1)


if __name__ == "__main__":
    unittest.main()
