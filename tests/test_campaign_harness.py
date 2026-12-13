# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Unit tests for the campaign harness under tests/campaign: PN11, bit errors, WAV round trips, spec loader, scoring, roll-up, trust gate, replay machinery, and the offline pipeline run
end to end with fake tools. Standard library only. Same discovery style as the workspace integration tests:

    python3 -m unittest discover -s tests -p 'test_campaign*.py' -v
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import socket
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock


CAMPAIGN_ROOT = Path(__file__).resolve().parent / "campaign"
sys.path.insert(0, str(CAMPAIGN_ROOT))
sys.dont_write_bytecode = True

import make_trust_reference  # noqa: E402
import merge_shards  # noqa: E402
import rollup  # noqa: E402
import run_offline  # noqa: E402
import run_replay  # noqa: E402
import trust_gate  # noqa: E402
from lib import campaign, decoders, payloads, replay, score, shards, spec as specmod, tools, trust, wavio  # noqa: E402


def smoke_spec() -> dict:
    return json.loads((CAMPAIGN_ROOT / "specs" / "smoke-offline.json").read_text(encoding="utf-8"))


class PayloadTests(unittest.TestCase):
    def test_pn11_reference_values(self):
        # reference values from the lane's campaign script (pathsim-campaign.py pn11_payload)
        data = payloads.pn11(512)
        self.assertEqual(data[:16].hex(), "80301e0cc7fb02e12cb3cf9e3cd9f7c5")
        self.assertEqual(hashlib.sha256(data).hexdigest(), "46b0171b50ed37c5d6e17c8b7e8b42b1290f9b7ae184c4bcb084e30b88502346")

    def test_pn11_has_period_2047_bits(self):
        bits = "".join(f"{byte:08b}" for byte in payloads.pn11(2 * 2047 // 8 + 3))
        self.assertEqual(bits[:2047], bits[2047:4094])
        self.assertNotEqual(bits[:2046], bits[1:2047])

    def test_pn11_length_and_prefix_property(self):
        self.assertEqual(len(payloads.pn11(1)), 1)
        self.assertEqual(payloads.pn11(100), payloads.pn11(300)[:100])

    def test_ramp_is_the_conformance_payload_of_the_low_and_high_rate_rows(self):
        self.assertEqual(payloads.ramp(8).hex(), "0b3055 7a9fc4e90e".replace(" ", ""))                # (i * 37 + 11) & 0xFF
        self.assertEqual(payloads.make("ramp", 300), payloads.ramp(300))
        self.assertEqual(payloads.ramp(300)[:256], payloads.ramp(256))
        self.assertEqual(len(payloads.ramp(512)), 512)

    def test_xorshift_reference_value_and_dispatch(self):
        self.assertEqual(payloads.xorshift(0x110B0000 + 600, 32).hex(), "1da2987760654a0419b42e2d7d2dff0631cf38d47cbd04b1ef529b9f3e058ec5")
        self.assertEqual(payloads.make("pn11", 8), payloads.pn11(8))
        for bad in (("xorshift", 8), ("nope", 8)):
            with self.assertRaises(ValueError):
                payloads.make(*bad)


class ScoreTests(unittest.TestCase):
    def test_bit_errors_counts_bits_missing_and_extra(self):
        self.assertEqual(score.bit_errors(b"\x00\xff\x0f", b"\x01\xff"), (1, 16, 1))
        self.assertEqual(score.bit_errors(b"\xaa", b"\xaa"), (0, 8, 0))
        self.assertEqual(score.bit_errors(b"\xaa", b""), (0, 0, 1))
        self.assertEqual(score.extra_bytes(b"ab", b"abcd"), 2)
        self.assertEqual(score.extra_bytes(b"ab", b"a"), 0)

    def test_wilson_bounds(self):
        low, high = score.wilson(9, 9)
        self.assertGreater(low, 0.6)
        self.assertEqual(high, 1.0)
        low, high = score.wilson(0, 10)
        self.assertEqual(low, 0.0)
        self.assertGreater(high, 0.2)
        self.assertEqual(score.wilson(0, 0), (0.0, 1.0))

    def test_aggregate_and_gates(self):
        bursts = [{"cell": "c", "decoder": "d", "seed": s, "exact": s != 2, "bit_errors": 0 if s != 2 else 5, "missing_bytes": 0, "extra_bytes": 0} for s in range(4)]
        rows = score.aggregate(bursts)
        self.assertEqual((rows[0]["n"], rows[0]["exact"], rows[0]["bit_errors"]), (4, 3, 5))
        self.assertTrue(score.evaluate_gates(rows, [{"cell": "c", "min_exact": 3}], "record")["passed"])
        result = score.evaluate_gates(rows, [{"cell": "c", "min_exact": 4}, {"cell": "missing", "min_exact": 1}], "enforce")
        self.assertFalse(result["passed"])
        self.assertEqual(len(result["failed"]), 2)


class ReportTests(unittest.TestCase):
    """parse_report scores the delivered copy: the first verdict the decoder prints, never a longer copy printed after it."""

    def test_first_delivered_copy_is_scored_not_the_longest(self):
        output = textwrap.dedent("""\
            burst=0 start=0.001 mode=150/long
              whole_burst_copy=stream turbo_exact_eom=0 stream_exact_eom=1
              payload_hex=0011
              eom=found eom_bit_errors=0
              exact_payload=yes expected_bytes=2 received_bytes=2 bit_errors=0
            burst=1 start=9.000 mode=150/long
              payload_hex=aabbccdd
              eom=not-found eom_bit_errors=7
              exact_payload=no expected_bytes=2 received_bytes=4 bit_errors=9
            """)
        report = decoders.parse_report(output, "150/long")
        self.assertEqual((report["payload_hex"], report["eom"], report["decoder_exact"], report["bursts"]), ("0011", True, True, 2))

    def test_pass_lines_are_not_the_delivery(self):
        # --two-pass prints each pass's line (with its own eom=) before the chosen pass's verdict.
        output = textwrap.dedent("""\
            burst=0 start=0.001 mode=300/long
            two_pass_payload pass=1 octets=4 eom=found eom_bit_errors=0 hex=aabbccdd
              payload_hex=aabb
              eom=not-found eom_bit_errors=7
              exact_payload=no expected_bytes=2 received_bytes=2 bit_errors=3
            """)
        report = decoders.parse_report(output, "300/long")
        self.assertEqual((report["payload_hex"], report["eom"], report["decoder_exact"]), ("aabb", False, False))

    def test_the_live_receivers_close_line_is_the_same_burst(self):
        # --receiver live prints a burst's begin line and, at its end, "burst=<n> close ...": one burst.
        output = textwrap.dedent("""            burst=0 start=0.001 timing=streaming mode=150/long
            burst=0 close route=windowed armed=1 paired=1 sequence=1
              payload_hex=0011
              eom=found eom_bit_errors=0
              exact_payload=yes expected_bytes=2 received_bytes=2 bit_errors=0
            """)
        report = decoders.parse_report(output, "150/long")
        self.assertEqual((report["bursts"], report["mode_ok"], report["payload_hex"]), (1, True, "0011"))

    def test_an_empty_first_delivery_stays_empty(self):
        output = "burst=0 mode=600/long\n  payload_hex=\n  eom=not-found\nburst=1 mode=600/long\n  payload_hex=00ff\n  eom=found\n"
        self.assertEqual(decoders.parse_report(output, "600/long")["payload_hex"], "")


class WavTests(unittest.TestCase):
    def test_roundtrip_16_bit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.wav"
            samples = [0, 1, -1, 32767, -32768, 1234]
            wavio.write_wav(path, 8000, samples)
            self.assertEqual(wavio.read_wav(path), (8000, 1, 2, samples))
            self.assertEqual(path.stat().st_size, 44 + 12)

    def test_roundtrip_24_bit_with_odd_length_pad_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.wav"
            samples = [0, 8388607, -8388608, -1, 5]   # 15 data bytes: odd, so the RIFF pad byte is needed
            wavio.write_wav(path, 48000, samples, width=3)
            raw = path.read_bytes()
            self.assertEqual(len(raw), 44 + 15 + 1)
            self.assertEqual(int.from_bytes(raw[4:8], "little"), len(raw) - 8)
            self.assertEqual(int.from_bytes(raw[40:44], "little"), 15)
            self.assertEqual(wavio.read_wav(path), (48000, 1, 3, samples))

    def test_header_and_lead_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.wav"
            wavio.write_wav(path, 48000, [1, 2, 3, 4])
            raw = path.read_bytes()
            self.assertEqual((raw[:4], raw[8:16], raw[36:40]), (b"RIFF", b"WAVEfmt ", b"data"))
        self.assertEqual(wavio.with_lead_silence([5, 6], 10, 0.3), [0, 0, 0, 5, 6])


class PooledScoreTests(unittest.TestCase):
    """The governed reading of a cell: conditional BER over acquired bursts, Poisson upper 95 % bound, Table verdict (compliance pool.py)."""

    def test_poisson_upper_bound_matches_the_chi_square_table(self):
        self.assertAlmostEqual(score.poisson_upper95(0), 2.9957, places=3)   # the rule of three
        self.assertAlmostEqual(score.poisson_upper95(1), 4.7439, places=3)
        self.assertAlmostEqual(score.poisson_upper95(7), 13.1478, places=3)
        self.assertAlmostEqual(score.poisson_upper95(10), 16.9622, places=3)

    def test_verdict_pass_unresolved_fail_and_no_data(self):
        self.assertEqual(score.table_verdict(0.0, 3.7e-6, 1e-5), "PASS")
        self.assertEqual(score.table_verdict(8.5e-6, 1.6e-5, 1e-5), "PASS (unresolved)")
        self.assertEqual(score.table_verdict(2.3e-3, 2.3e-3, 1e-5), "FAIL")
        self.assertEqual(score.table_verdict(None, None, 1e-5), "NO DATA")

    def test_aggregate_counts_acquired_and_eom_and_pools_only_acquired_bits(self):
        def burst(seed, exact, errors, bits, acquired=True, eom=True):
            return {"cell": "c", "decoder": "d", "seed": seed, "exact": exact, "bit_errors": errors, "compared_bits": bits, "missing_bytes": 0, "mode_ok": acquired, "eom": eom}
        bursts = [burst(1, True, 0, 2048), burst(2, True, 0, 2048), burst(3, False, 7, 2048, eom=False), burst(4, False, 900, 2048, acquired=False, eom=False)]
        row = score.aggregate(bursts)[0]
        self.assertEqual((row["n"], row["exact"], row["acquired"], row["eom"]), (4, 2, 3, 2))
        self.assertEqual(row["bit_errors"], 907)                                  # every burst, as before
        self.assertEqual((row["conditional_bit_errors"], row["conditional_bits"]), (7, 3 * 2048))   # only the acquired ones
        self.assertAlmostEqual(row["ber"], 7 / 6144)
        self.assertAlmostEqual(row["upper95_ber"], score.poisson_upper95(7) / 6144)
        self.assertNotIn("verdict", row)
        verdict_row = score.aggregate(bursts, {"c": 1e-2})[0]
        self.assertEqual((verdict_row["target_ber"], verdict_row["verdict"]), (1e-2, "PASS"))   # BER 1.1e-3 and u95 2.1e-3, both within 1e-2
        self.assertEqual(score.aggregate(bursts, {"c": 2e-3})[0]["verdict"], "PASS (unresolved)")   # BER within, u95 not
        self.assertEqual(score.aggregate(bursts, {"c": 1e-5})[0]["verdict"], "FAIL")
        none_acquired = [burst(1, False, 100, 2048, acquired=False, eom=False)]
        self.assertEqual(score.aggregate(none_acquired, {"c": 1e-5})[0]["verdict"], "NO DATA")
        self.assertIsNone(score.aggregate(none_acquired)[0]["ber"])


class SpecTests(unittest.TestCase):
    def test_shipped_specs_are_valid(self):
        for path in sorted((CAMPAIGN_ROOT / "specs").glob("*.json")):
            if path.name in ("trust-reference.json", "trust-reference-linux.json"):
                continue
            spec, digest = specmod.load(path)
            self.assertEqual(len(digest), 64, path.name)

    def test_waveform_family_selects_the_mode_set(self):
        # A spec names its family; each family takes only its own rates and interleavers, and m110a is the default.
        spec = smoke_spec()
        self.assertEqual(specmod.validate(json.loads(json.dumps(spec)))["waveform"], "m110a")
        appendix_c = json.loads(json.dumps(spec))
        appendix_c["waveform"] = "m110b"
        for cell in appendix_c["cells"]:
            cell["rate"], cell["interleave"] = "9600", "VL"
        self.assertEqual(specmod.validate(appendix_c)["waveform"], "m110b")
        mixed = json.loads(json.dumps(appendix_c))
        mixed["cells"][0]["rate"], mixed["cells"][0]["interleave"] = "600", "long"
        with self.assertRaisesRegex(specmod.SpecError, "for waveform m110b"):
            specmod.validate(mixed)
        a_with_c = json.loads(json.dumps(spec))
        a_with_c["cells"][0]["interleave"] = "VL"
        with self.assertRaisesRegex(specmod.SpecError, "for waveform m110a"):
            specmod.validate(a_with_c)
        unknown = json.loads(json.dumps(spec))
        unknown["waveform"] = "m141"
        with self.assertRaisesRegex(specmod.SpecError, "waveform must be one of"):
            specmod.validate(unknown)



    def test_linux_reference_preserves_cases_and_exact_expectations(self):
        root = CAMPAIGN_ROOT / "specs"
        old = json.loads((root / "trust-reference.json").read_text(encoding="utf-8"))
        new = json.loads((root / "trust-reference-linux.json").read_text(encoding="utf-8"))
        spec, _ = specmod.load(root / "smoke-offline-linux.json")
        rows = trust.validate_reference(new, spec)
        key = lambda row: (row["cell"], row["seed"], row["golden"])
        self.assertEqual([key(row) for row in rows], [key(row) for row in old["bursts"]])
        for before, after in zip(old["bursts"], rows):
            self.assertRegex(after["render_sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(set(before["decoders"]), set(after["decoders"]))
            for name, outcome in before["decoders"].items():
                if outcome["exact"]:
                    self.assertEqual(after["decoders"][name], outcome)

    def test_smoke_spec_has_45_bursts_and_moderate_channel(self):
        spec = specmod.validate(smoke_spec())
        self.assertEqual(sum(len(specmod.seeds_of(cell)) for cell in spec["cells"]), 45)
        self.assertEqual(spec["cells"][0]["channel"], {"type": "fading", "delay_ms": 1.0, "spread_hz": 0.5})

    def test_linux_spec_differs_only_in_tools(self):
        linux = json.loads((CAMPAIGN_ROOT / "specs" / "smoke-offline-linux.json").read_text(encoding="utf-8"))
        windows = smoke_spec()
        self.assertEqual(linux["cells"], windows["cells"])
        self.assertEqual(linux["decoders"], windows["decoders"])
        self.assertEqual(linux["tools"]["chain"], "pathsim_chain")

    def test_seeds_extra_not_duplicated(self):
        self.assertEqual(specmod.seeds_of({"seeds": {"start": 5, "count": 3, "extra": [6, 9]}}), [5, 6, 7, 9])

    def test_cell_target_and_cell_decoders_are_validated(self):
        base = copy.deepcopy(smoke_spec())
        base["decoders"].append({"name": "gov", "args": ["--engine", "siso"]})
        ok = copy.deepcopy(base)
        ok["cells"][0]["target_ber"] = 1e-5
        ok["cells"][0]["decoders"] = ["gov"]
        spec = specmod.validate(ok)
        self.assertEqual(specmod.cell_targets(spec), {spec["cells"][0]["id"]: 1e-5})
        self.assertEqual([d["name"] for d in specmod.cell_decoders(spec, spec["cells"][0])], ["gov"])
        self.assertEqual([d["name"] for d in specmod.cell_decoders(spec, spec["cells"][1])], ["prod", "live", "gov"])   # no list: every decoder
        for key, bad in (("target_ber", 0), ("target_ber", -1e-5), ("target_ber", "1e-5"), ("decoders", []), ("decoders", ["nope"]), ("decoders", ["gov", "gov"]), ("decoders", "gov")):
            broken = copy.deepcopy(base)
            broken["cells"][0][key] = bad
            with self.assertRaises(specmod.SpecError, msg=f"{key}={bad!r}"):
                specmod.validate(broken)

    def test_decoder_tool_defaults_to_the_app_decoder_and_rx_decode_needs_its_binary_name(self):
        base = copy.deepcopy(smoke_spec())
        self.assertEqual({d["tool"] for d in specmod.validate(copy.deepcopy(base))["decoders"]}, {"decode"})
        needs_name = copy.deepcopy(base)
        needs_name["decoders"].append({"name": "rx", "tool": "rx_decode", "args": []})
        with self.assertRaises(specmod.SpecError):
            specmod.validate(needs_name)
        needs_name["tools"]["rx_decode"] = "m110_rx_decode"
        self.assertEqual([d["tool"] for d in specmod.validate(needs_name)["decoders"]], ["decode", "decode", "rx_decode"])  # prod, live, rx
        for bad in ("nope", "tx", 7):
            broken = copy.deepcopy(needs_name)
            broken["decoders"][-1]["tool"] = bad
            with self.assertRaises(specmod.SpecError, msg=repr(bad)):
                specmod.validate(broken)

    def test_payload_cap_is_optional_positive_and_covers_every_payload(self):
        self.assertNotIn("maximum_payload_octets", specmod.validate(smoke_spec()))   # absent: each burst is decoded with its payload length as the cap
        ok = smoke_spec()
        ok["maximum_payload_octets"] = 4096
        self.assertEqual(specmod.validate(ok)["maximum_payload_octets"], 4096)
        for bad in (0, -1, 100, True, "4096"):   # 100 is below the 256 B and 512 B payloads of the smoke cells
            spec = smoke_spec()
            spec["maximum_payload_octets"] = bad
            with self.assertRaises(specmod.SpecError, msg=repr(bad)):
                specmod.validate(spec)

    def test_rejections(self):
        def broken(mutate):
            spec = copy.deepcopy(smoke_spec())
            mutate(spec)
            with self.assertRaises(specmod.SpecError):
                specmod.validate(spec)
        broken(lambda s: s.update(schema="campaign.spec/2"))
        broken(lambda s: s["tools"].pop("decode"))
        broken(lambda s: s["decoders"].clear())
        broken(lambda s: s["cells"][0].update(rate="601"))
        broken(lambda s: s["cells"][0].update(clock_ppm=1000))
        broken(lambda s: s["cells"][0].update(channel={"type": "ocean"}))
        broken(lambda s: s["cells"][0]["payload"].update(kind="random"))
        broken(lambda s: s["cells"][1].update(id=s["cells"][0]["id"]))
        broken(lambda s: s.update(gates=[{"cell": "nope", "min_exact": 1}]))
        broken(lambda s: s.update(gates_mode="maybe"))

    def test_replay_section_is_validated_and_defaults_filled(self):
        spec = specmod.validate(copy.deepcopy(json.loads((CAMPAIGN_ROOT / "specs" / "replay-two-receivers.json").read_text(encoding="utf-8"))))
        self.assertEqual(spec["decoders"], [])
        self.assertEqual(spec["replay"]["columns"][1]["conf"], {"dual_receiver": "true"})
        for mutate in (lambda r: r.pop("columns"), lambda r: r.update(host_exe=""), lambda r: r.update(base_port=80), lambda r: r["columns"].append(dict(r["columns"][0])),
                       lambda r: r.update(cap_seconds=-1), lambda r: r.update(host_sha256="abc")):
            broken = json.loads((CAMPAIGN_ROOT / "specs" / "replay-two-receivers.json").read_text(encoding="utf-8"))
            mutate(broken["replay"])
            with self.assertRaises(specmod.SpecError):
                specmod.validate(broken)

    def test_load_returns_file_hash_and_rejects_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            text = json.dumps(smoke_spec())
            path.write_text(text, encoding="utf-8")
            spec, digest = specmod.load(path)
            self.assertEqual(digest, hashlib.sha256(text.encode("utf-8")).hexdigest())
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(specmod.SpecError):
                specmod.load(path)

    def test_env_expansion(self):
        with mock.patch.dict(os.environ, {"CAMPAIGN_TEST_DIR": "xyz"}):
            self.assertEqual(specmod.expand_env("$CAMPAIGN_TEST_DIR/bin"), "xyz/bin")
        os.environ.pop("CAMPAIGN_TEST_UNSET", None)
        with self.assertRaises(specmod.SpecError):
            specmod.expand_env("$CAMPAIGN_TEST_UNSET/bin")


class TableSpecTests(unittest.TestCase):
    """The shipped table101-*.json specs are the governed Table 10.1 matrix of the Windows lanes (scripts/pathsim-campaign.py CONDITIONS, runs/baseline-main block sizes) on the Linux chain."""

    # row -> (rate, interleave, delay_ms, spread_hz, snr_db, payload bytes)
    ROWS = {
        "2400L": ("2400", "long", 2.0, 1.0, 18.0, 512), "1200L": ("1200", "long", 2.0, 1.0, 11.0, 512), "600L": ("600", "long", 2.0, 1.0, 7.0, 512),
        "300L": ("300", "long", 5.0, 5.0, 7.0, 256), "150L": ("150", "long", 5.0, 5.0, 5.0, 256), "75L": ("75", "long", 5.0, 5.0, 2.0, 256),
        "2400H": ("2400", "long", 2.0, 5.0, 30.0, 512), "2400V": ("2400", "long", 5.0, 1.0, 30.0, 512),
        "2400S": ("2400", "short", 2.0, 1.0, 18.0, 512), "1200S": ("1200", "short", 2.0, 1.0, 11.0, 512), "600S": ("600", "short", 2.0, 1.0, 7.0, 512),
        "300S": ("300", "short", 5.0, 5.0, 7.0, 256), "150S": ("150", "short", 5.0, 5.0, 5.0, 256),
    }
    # row -> {seed block: bursts} for the verdict (gov) decoder, the same seeds the Windows lanes ran
    BLOCKS = {
        "300L": {60000: 400, 61000: 400, 62000: 1000, 63000: 1000}, "600L": {60000: 300, 61000: 300, 62000: 400}, "1200L": {60000: 200, 61000: 200, 62000: 400},
        "2400L": {60000: 200, 61000: 1000, 62000: 200}, "150L": {60000: 400, 61000: 400}, "75L": {60000: 400, 61000: 400},
        "2400H": {60000: 200, 61000: 200}, "2400V": {60000: 200, 61000: 200},
        "300S": {60000: 400}, "600S": {60000: 400}, "1200S": {60000: 400}, "2400S": {60000: 200}, "150S": {60000: 200},
    }
    ENHANCED = ["--engine", "siso", "--cw-cancel", "--timing-track", "--turbo-cir-smoothing", "0.5", "--turbo-cir-adaptive", "8", "--turbo-cir-noise-aware"]

    def specs(self):
        paths = sorted((CAMPAIGN_ROOT / "specs").glob("table101-*.json"))
        self.assertTrue(paths)
        return [(path.name, specmod.load(path)[0]) for path in paths]

    def test_every_cell_is_a_governed_row_on_the_linux_chain(self):
        for name, spec in self.specs():
            self.assertEqual(spec["tools"]["chain"], "pathsim_chain", name)
            self.assertEqual(spec["maximum_payload_octets"], 4096, name)   # the decoder's own default: the Windows trials pass no cap
            self.assertEqual(spec["gates"], [], name)
            for cell in spec["cells"]:
                row, block = cell["id"].rsplit("-", 1)
                rate, interleave, delay, spread, snr, size = self.ROWS[row]
                self.assertEqual((cell["rate"], cell["interleave"], cell["snr_db"], cell["payload"]), (rate, interleave, snr, {"kind": "pn11", "bytes": size}), cell["id"])
                self.assertEqual(cell["channel"], {"type": "fading", "delay_ms": delay, "spread_hz": spread}, cell["id"])
                self.assertEqual(cell["snr_offset_db"], -0.40, cell["id"])
                self.assertEqual(cell["seeds"]["start"], int(block), cell["id"])

    def test_decoders_are_the_governed_configurations(self):
        for name, spec in self.specs():
            decoders = {decoder["name"]: decoder["args"] for decoder in spec["decoders"]}
            adaptive = "75L" in name
            self.assertEqual(decoders["gov"], ["--engine", "adaptive", "--loss-of-lock-frames", "1000000"] if adaptive else ["--engine", "siso"], name)
            if "gov-extra" in name:
                self.assertEqual(set(decoders), {"gov"}, name)
            else:
                self.assertEqual(decoders["prod"], ["--engine", "adaptive", "--loss-of-lock-frames", "1000000", "--cw-cancel", "--timing-track"] if adaptive else self.ENHANCED, name)

    def test_the_specs_together_run_the_windows_matrix_once(self):
        seen: dict[str, dict[int, int]] = {}
        for name, spec in self.specs():
            for cell in spec["cells"]:
                row, block = cell["id"].rsplit("-", 1)
                self.assertNotIn(int(block), seen.setdefault(row, {}), cell["id"])   # no block in two specs
                seen[row][int(block)] = cell["seeds"]["count"]
        self.assertEqual(seen, self.BLOCKS)
        self.assertEqual(sum(sum(blocks.values()) for blocks in seen.values()), 10000)


class ShardTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(shards.parse("2/5"), (2, 5))
        for bad in ("0/3", "4/3", "x", "1/", "/3", "1-3", ""):
            with self.assertRaises(shards.ShardError, msg=bad):
                shards.parse(bad)

    def test_select_is_a_partition_that_spreads_each_cell(self):
        spec = specmod.validate(smoke_spec())
        tasks = shards.plan(spec)
        self.assertEqual(len(tasks), 45)
        for count in (1, 2, 4, 7, 45, 50):
            parts = [shards.select(tasks, index, count) for index in range(1, count + 1)]
            flat = [(cell["id"], seed) for part in parts for cell, seed in part]
            self.assertEqual(sorted(flat), sorted((cell["id"], seed) for cell, seed in tasks), count)   # every task once
            self.assertLessEqual(max(map(len, parts)) - min(map(len, parts)), 1, count)                    # balanced
        quarter = shards.select(tasks, 1, 4)
        self.assertTrue(all(sum(1 for cell, _ in quarter if cell["id"] == c["id"]) >= 1 for c in spec["cells"]))   # every cell appears in a shard

    def test_expected_keys_follow_the_cell_decoder_lists(self):
        spec = smoke_spec()
        spec["decoders"].append({"name": "gov", "args": ["--engine", "siso"]})
        spec["cells"][0]["decoders"] = ["gov"]
        spec = specmod.validate(spec)
        keys = shards.expected_keys(spec)
        first = spec["cells"][0]["id"]
        self.assertEqual({d for c, _s, d in keys if c == first}, {"gov"})
        self.assertEqual({d for c, _s, d in keys if c != first}, {"prod", "live", "gov"})


class RollupTests(unittest.TestCase):
    @staticmethod
    def summary(exact_by_seed: dict) -> dict:
        bursts = [{"cell": "c", "decoder": "d", "seed": seed, "exact": ok, "bit_errors": 0 if ok else 9, "missing_bytes": 0} for seed, ok in exact_by_seed.items()]
        return {"schema": "campaign.summary/1", "bursts": bursts, "cells": score.aggregate(bursts)}

    def test_compare_lists_better_and_worse(self):
        result = rollup.compare([self.summary({1: True, 2: False, 3: True}), self.summary({1: True, 2: True, 3: False})], ["A", "B"])
        self.assertEqual(result["table"][0]["columns"][0]["exact"], 2)
        self.assertEqual({(d["seed"], d["exact"]) for d in result["differences"]}, {(2, True), (3, False)})
        text = rollup.render(result)
        self.assertIn("WORSE", text)
        self.assertIn("better", text)

    def test_identical_summaries_have_no_differences(self):
        a = self.summary({1: True, 2: False})
        self.assertEqual(rollup.compare([a, copy.deepcopy(a)], ["A", "B"])["differences"], [])


class TrustTests(unittest.TestCase):
    def reference(self, spec):
        cell = spec["cells"][0]["id"]
        outcome = {"exact": True, "bit_errors": 0, "bytes": 512, "extra_bytes": 0}
        return {"schema": "campaign.trustref/1", "bursts": [{"cell": cell, "seed": 1, "golden": True, "render_sha256": "a" * 64, "decoders": {"prod": outcome}},
                                                          {"cell": cell, "seed": 2, "golden": False, "render_sha256": "b" * 64, "decoders": {"prod": dict(outcome, exact=False, bit_errors=7)}}]}

    @staticmethod
    def record(seed, sha, exact, errors):
        return [{"cell": "c", "seed": seed, "decoder": "prod", "render_sha256": sha, "exact": exact, "bit_errors": errors, "bytes": 512, "extra_bytes": 0}]

    def test_identical_candidate(self):
        spec = specmod.validate(smoke_spec())
        reference = self.reference(spec)
        rows = [trust.compare_burst(reference["bursts"][0], self.record(1, "a" * 64, True, 0)), trust.compare_burst(reference["bursts"][1], self.record(2, "b" * 64, False, 7))]
        verdict = trust.verdict(rows)
        self.assertTrue(verdict["identical"])
        self.assertEqual((verdict["renders_identical"], verdict["golden_identical"], verdict["decodes_identical"]), (2, 1, 2))

    def test_differences_are_recorded_not_hidden(self):
        spec = specmod.validate(smoke_spec())
        reference = self.reference(spec)
        rows = [trust.compare_burst(reference["bursts"][0], self.record(1, "c" * 64, True, 0)), trust.compare_burst(reference["bursts"][1], self.record(2, "b" * 64, False, 9))]
        verdict = trust.verdict(rows)
        self.assertFalse(verdict["identical"])
        self.assertEqual((verdict["renders_identical"], verdict["golden_identical"], verdict["decodes_identical"], verdict["decodes_identical_on_identical_render"]), (1, 0, 1, 0))
        self.assertEqual(rows[1]["decoders"]["prod"]["differences"], ["bit_errors"])
        text = trust.markdown("x", verdict, rows)
        self.assertIn("DIFFERENCES RECORDED", text)
        self.assertIn("DIFFERENT", text)

    def test_infrastructure_error_is_not_identical(self):
        spec = specmod.validate(smoke_spec())
        reference = self.reference(spec)
        failed = [{"cell": "c", "seed": 1, "decoder": "prod", "exact": False, "bit_errors": 4096, "bytes": 0, "extra_bytes": 0, "error": "tool missing"}]
        row = trust.compare_burst(reference["bursts"][0], failed)
        self.assertFalse(trust.verdict([row])["identical"])
        self.assertEqual(trust.verdict([row])["infrastructure_errors"], 1)

    def test_reference_validation(self):
        spec = specmod.validate(smoke_spec())
        good = self.reference(spec)
        self.assertEqual(len(trust.validate_reference(good, spec)), 2)
        for mutate in (lambda r: r.update(schema="x"), lambda r: r.update(bursts=[]), lambda r: r["bursts"][0].update(cell="nope"), lambda r: r["bursts"][0]["decoders"].update(other={}),
                       lambda r: r["bursts"][0]["decoders"]["prod"].pop("bit_errors")):
            broken = copy.deepcopy(good)
            mutate(broken)
            with self.assertRaises(trust.TrustError):
                trust.validate_reference(broken, spec)

    def test_live_has_no_trust_reference_yet_and_the_report_says_so(self):
        # The shipped reference names prod only; the spec also decodes live, which is never compared until its own reference is released (ci-golden-data).
        spec, _ = specmod.load(CAMPAIGN_ROOT / "specs" / "smoke-offline-linux.json")
        reference = json.loads((CAMPAIGN_ROOT / "specs" / "trust-reference-linux.json").read_text(encoding="utf-8"))
        self.assertEqual(trust.unreferenced_decoders(reference, spec), ["live"])
        row = trust.compare_burst(reference["bursts"][0], [{"decoder": d, "render_sha256": reference["bursts"][0]["render_sha256"], **reference["bursts"][0]["decoders"]["prod"]}
                                                           for d in ("prod", "live")])
        self.assertEqual(set(row["decoders"]), {"prod"})  # live is decoded, not compared
        text = trust.markdown("smoke-offline-linux", trust.verdict([row]), [row], trust.unreferenced_decoders(reference, spec))
        self.assertIn("- live: no trust reference yet (decoded, not compared)", text)
        self.assertNotIn("no trust reference", trust.markdown("x", trust.verdict([row]), [row]))

    def test_shipped_reference_matches_the_shipped_specs(self):
        reference = json.loads((CAMPAIGN_ROOT / "specs" / "trust-reference.json").read_text(encoding="utf-8"))
        for name in ("smoke-offline.json", "smoke-offline-linux.json"):
            spec, _ = specmod.load(CAMPAIGN_ROOT / "specs" / name)
            bursts = trust.validate_reference(reference, spec)
            self.assertEqual(len(bursts), 20)
            self.assertEqual(sum(1 for b in bursts if b["golden"]), 3)

    def test_make_reference_picks_misses_first_and_marks_golden(self):
        bursts = []
        for cell in ("a", "b", "c", "d"):
            for seed in range(6):
                exact = seed not in (2, 3)
                bursts.append({"cell": cell, "decoder": "prod", "seed": seed, "exact": exact, "bit_errors": 0 if exact else 5, "bytes": 512, "extra_bytes": 0, "render_sha256": f"{cell}{seed}"})
        summary = {"schema": "campaign.summary/1", "name": "n", "spec_sha256": "s" * 64, "started_utc": "t", "host": {"python": "3", "platform": "p"}, "tools": {"tx": {"sha256": "t" * 64}}, "bursts": bursts}
        reference = make_trust_reference.build(summary, per_cell=4, golden=2)
        by_cell = {}
        for burst in reference["bursts"]:
            by_cell.setdefault(burst["cell"], []).append(burst)
        self.assertEqual({k: len(v) for k, v in by_cell.items()}, {"a": 4, "b": 4, "c": 4, "d": 4})
        self.assertEqual([b["seed"] for b in by_cell["a"]], [0, 1, 2, 3])        # both misses (2, 3) plus the first two hits
        self.assertEqual([b["cell"] for b in reference["bursts"] if b["golden"]], ["a", "b"])
        self.assertEqual(reference["origin"]["tools"], {"tx": "t" * 64})


class ReplayParsingTests(unittest.TestCase):
    def test_conf_merges_replay_and_column_with_later_keys_winning(self):
        rp = {"conf": {"receive_engine": "turbo", "x": "1"}}
        text = replay.build_conf("a b/c", 23000, 23001, "600L", rp, {"name": "dual", "conf": {"dual_receiver": "true", "x": "2"}})
        self.assertIn("control_port=23000\n", text)
        self.assertIn("data_rate=600L\n", text)
        self.assertIn("input_device=file:\n", text)
        self.assertIn("dual_receiver=true\n", text)
        self.assertIn("x=2\n", text)
        self.assertNotIn("x=1\n", text)
        self.assertIn("position_id=M110-REPLAY-a-b-c\n", text)

    def test_data_rate_letters(self):
        self.assertEqual(replay.data_rate_of({"rate": "600", "interleave": "long"}), "600L")
        self.assertEqual(replay.data_rate_of({"rate": "2400", "interleave": "short"}), "2400S")

    def test_parse_host_log(self):
        text = textwrap.dedent("""\
            STW_DUAL t=11045 ms second receiver paired with the burst (begins 0 samples apart)
            STW_END t=20795 ms blocks=2 eom=1 armed=1 second=1
            STW_FINAL t=20796 ms armed=1 next_block=0 end_blocks=2
            STW_DUAL second receiver has no decode of [0,2); this burst continues on the primary
            STW_DUAL burst windows=2 from_second=1 switches=1
            STW_DIAG command_drops=0 octet_drops=0 dte_busy=0 max_cmd_depth=4896/524288 octet_cap=131072
            STW_FINAL_DONE t=21700 ms windows=2
            STW_RX_TIME t=21700 ms blocks=10 mean_us=1.0
            host: PC audio capture stall #1 at 19:35:32; engine gap >= 0 ms
            """)
        facts = replay.parse_host_log(text)
        self.assertEqual((facts["windows"], facts["from_second"], facts["switches"], facts["second_no_decode"], facts["max_cmd_depth"], facts["capture_stalls"]), (2, 1, 1, 1, 4896, 1))
        self.assertEqual((facts["stw_end_ms"], facts["stw_final_ms"], facts["stw_final_done_ms"], facts["stw_final_done_seen"]), (20795, 20796, 21700, True))
        empty = replay.parse_host_log("MODEM READY\n")
        self.assertEqual((empty["windows"], empty["stw_end_ms"], empty["stw_final_done_seen"]), (0, None, False))


FAKE_HOST = '''
import os, socket, sys, time
conf = dict(line.split("=", 1) for line in open(sys.argv[sys.argv.index("--config") + 1]).read().splitlines() if "=" in line)
mode = os.environ["FAKE_MODE"]
if mode == "crash":
    print("host: start failed", flush=True)
    sys.exit(3)
control = socket.socket(); control.bind(("127.0.0.1", int(conf["control_port"]))); control.listen(1)
data = socket.socket(); data.bind(("127.0.0.1", int(conf["data_port"]))); data.listen(1)
print("MODEM READY", flush=True)
c, _ = control.accept(); d, _ = data.accept()
time.sleep(0.5)
c.sendall(b"STATUS:RX:600 BPS LONG\\n")
time.sleep(0.5)
print("STW_END t=100 ms blocks=2 eom=1", flush=True)
c.sendall(b"STATUS:RX:NO DCD\\n")
time.sleep(0.3)
payload = open(os.environ["FAKE_PAYLOAD"], "rb").read()
d.sendall(payload if mode != "short" else payload[:-4])
if mode in ("final", "short"):
    print("STW_FINAL_DONE t=200 ms windows=1", flush=True)
time.sleep(60)
'''


class ReplayRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.host_script = self.root / "fake_host.py"
        self.host_script.write_text(FAKE_HOST, encoding="utf-8")
        self.payload = payloads.pn11(64)
        self.payload_path = self.root / "payload.bin"
        self.payload_path.write_bytes(self.payload)
        self.wav = self.root / "in.wav"
        wavio.write_wav(self.wav, 48000, [0] * 100)
        self.replay = {"cap_seconds": 8.0, "after_seconds": 1.5, "final_done_grace_seconds": 0.3, "conf": {}}
        sockets = [socket.socket() for _ in range(2)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        self.ports = tuple(s.getsockname()[1] for s in sockets)
        for s in sockets:
            s.close()

    def run_host(self, mode):
        env = {"FAKE_MODE": mode, "FAKE_PAYLOAD": str(self.payload_path)}
        with mock.patch.dict(os.environ, env):
            return replay.run_one([sys.executable, str(self.host_script)], self.wav, self.payload, "600L", "t-1", {"name": "single", "conf": {}}, self.replay, 2.0, self.ports, self.root / "out")

    def test_ends_on_final_done_and_keeps_log_and_bytes(self):
        record = self.run_host("final")
        self.assertTrue(record["exact"])
        self.assertEqual((record["bytes"], record["bit_errors"], record["ended_on"], record["stw_final_done_seen"]), (64, 0, "final_done", True))
        self.assertTrue((self.root / "out" / "t-1.single.log").is_file())
        self.assertEqual((self.root / "out" / "t-1.single.bin").read_bytes(), self.payload)

    def test_falls_back_to_no_dcd_tail_without_final_done(self):
        record = self.run_host("nofinal")
        self.assertTrue(record["exact"])
        self.assertEqual(record["ended_on"], "no_dcd_tail")
        self.assertFalse(record["stw_final_done_seen"])

    def test_short_output_is_scored_not_exact(self):
        record = self.run_host("short")
        self.assertFalse(record["exact"])
        self.assertEqual((record["bytes"], record["missing_bytes"]), (60, 4))

    def test_host_that_exits_early_is_an_error_record(self):
        record = self.run_host("crash")
        self.assertIn("host exited early", record["error"])
        self.assertFalse(record["exact"])
        self.assertEqual(record["exit"], 3)

    def test_padded_pcm16_adds_the_lead_and_converts_24_bit(self):
        source = self.root / "r24.wav"
        wavio.write_wav(source, 48000, [256 * 100, -256 * 100, 0], width=3)
        target = self.root / "padded.wav"
        duration = run_replay.padded_pcm16(source, target, 0.001)
        rate, channels, width, samples = wavio.read_wav(target)
        self.assertEqual((rate, channels, width), (48000, 1, 2))
        self.assertEqual(samples, [0] * 48 + [100, -100, 0])
        self.assertAlmostEqual(duration, 51 / 48000)


class PipelineTests(unittest.TestCase):
    """run_offline end to end with fake tools: the tools' command lines, the aggregation, the gates, the exit codes and the summary files."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("m110_tx_to_pcm", "m110_wav_resample", "pathsim", "m110_app_decode"):
            (self.bin / tools.exe_name(name)).write_bytes(b"fake " + name.encode())
        self.calls: list[list[str]] = []
        self.fail_decode_for: set[int] = set()
        spec = smoke_spec()
        spec["decoders"] = [d for d in spec["decoders"] if d["name"] == "prod"]  # the pipeline's mechanics, one decoder (the shipped spec also runs live)
        spec["cells"] = spec["cells"][:2]
        for cell in spec["cells"]:
            cell["seeds"] = {"start": 100, "count": 4, "extra": []}
        spec["gates"] = [{"cell": spec["cells"][0]["id"], "min_exact": 3}, {"cell": spec["cells"][1]["id"], "min_exact": 3}]
        self.spec = spec
        self.spec_path = self.root / "spec.json"

    def write_spec(self):
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")

    def fake_run(self, command, timeout=None):
        command = [str(part) for part in command]
        self.calls.append(command)
        name = Path(command[0]).name.lower()
        if name.startswith("m110_tx_to_pcm"):
            wavio.write_wav(command[3], 48000, [1, 2, 3, 4], width=3)
            return 0, "wrote\n"
        if name.startswith("m110_wav_resample"):
            rate = int(command[3])
            seed_marker = wavio.read_wav(command[1])[3][0]
            wavio.write_wav(command[2], rate, [seed_marker, 2, 3, 4])
            return 0, ""
        if name.startswith("pathsim"):
            seed = int(command[command.index("--seed") + 1])
            wavio.write_wav(command[-1], 8000, [seed, 2, 3, 4])
            return 0, ""
        if name.startswith(("m110_app_decode", "m110_rx_decode")):
            seed = wavio.read_wav(command[1])[3][0]
            payload = Path(command[command.index("--expect-file") + 1]).read_bytes()
            if seed in self.fail_decode_for:
                return 1, "decoder crashed\n"
            if seed % 2 == 0:
                return 0, f"burst=1 mode=600/long\npayload_hex={payload.hex()}\neom=found\nexact_payload=yes\n"
            damaged = bytes([payload[0] ^ 0x01]) + payload[1:]
            return 0, f"burst=1 mode=600/long\npayload_hex={damaged.hex()}\neom=found\n"
        raise AssertionError(f"unexpected tool {command[0]}")

    def run_main(self, *extra, out_name="out"):
        self.write_spec()
        out = self.root / out_name
        with mock.patch.object(tools, "run", self.fake_run), mock.patch.dict(os.environ, {"CAMPAIGN_BIN": str(self.bin)}):
            code = run_offline.main(["--spec", str(self.spec_path), "--out", str(out), "--jobs", "2", *extra])
        return code, out

    def test_end_to_end_summary_gates_and_files(self):
        code, out = self.run_main()
        self.assertEqual(code, 0)
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["schema"], "campaign.summary/1")
        rows = {row["cell"]: row for row in summary["cells"]}
        self.assertEqual({c: (r["exact"], r["n"]) for c, r in rows.items()}, {"600L-mod-5dB": (2, 4), "300L-mod-1dB": (2, 4)})
        self.assertEqual(rows["600L-mod-5dB"]["bit_errors"], 2)   # the two odd seeds each carry one flipped bit
        self.assertFalse(summary["gates"]["passed"])             # min_exact 3 against 2: recorded, but the mode is 'record'
        self.assertEqual(summary["gates"]["mode"], "record")
        self.assertEqual(len(summary["bursts"]), 8)
        self.assertEqual(set(summary["tools"]), {"tx", "resample", "channel", "decode"})
        self.assertTrue((out / "summary.md").is_file())
        self.assertEqual(len((out / "bursts.jsonl").read_text(encoding="utf-8").splitlines()), 8)
        self.assertEqual(len(list((out / "logs").glob("*.log"))), 8)
        decode_calls = [c for c in self.calls if Path(c[0]).name.lower().startswith("m110_app_decode")]
        self.assertTrue(all("--single-burst" in c and c[-2] == "--maximum-payload-octets" for c in decode_calls))
        self.assertTrue(all(any(arg == "--turbo-cir-noise-aware" for arg in c) for c in decode_calls))
        pathsim_calls = [c for c in self.calls if Path(c[0]).name.lower().startswith("pathsim")]
        self.assertTrue(all(c[c.index("--snr") + 1] in ("4.6", "0.6") for c in pathsim_calls))   # target - 0.40
        self.assertTrue(all(c[c.index("--spread") + 1] == "0.5" and c[c.index("--delay2") + 1] == "1" for c in pathsim_calls))

    def test_spec_payload_cap_replaces_the_payload_length_cap(self):
        self.spec["maximum_payload_octets"] = 4096
        code, out = self.run_main()
        self.assertEqual(code, 0)
        decode_calls = [c for c in self.calls if Path(c[0]).name.lower().startswith("m110_app_decode")]
        self.assertEqual(len(decode_calls), 8)
        self.assertTrue(all(c[-2:] == ["--maximum-payload-octets", "4096"] for c in decode_calls))

    def test_summary_rows_carry_acquisition_eom_pooled_ber_and_the_table_verdict(self):
        self.spec["cells"][0]["target_ber"] = 1e-3
        code, out = self.run_main()
        self.assertEqual(code, 0)
        rows = {row["cell"]: row for row in json.loads((out / "summary.json").read_text(encoding="utf-8"))["cells"]}
        first = rows["600L-mod-5dB"]            # the fake decoder reports mode 600/long, which this cell expects
        self.assertEqual((first["n"], first["acquired"], first["eom"], first["exact"]), (4, 4, 4, 2))
        self.assertEqual(first["conditional_bit_errors"], 2)
        self.assertEqual(first["verdict"], "PASS")   # 2 bit errors in 16,384 acquired bits: BER 1.2e-4, u95 3.8e-4, within 1e-3
        self.assertEqual(first["target_ber"], 1e-3)
        second = rows["300L-mod-1dB"]           # expects 300/long, the fake says 600/long: never acquired
        self.assertEqual((second["acquired"], second["ber"]), (0, None))
        self.assertNotIn("verdict", second)     # no target named for this cell
        text = (out / "summary.md").read_text(encoding="utf-8")
        self.assertIn("Table verdict", text)

    def test_every_burst_carries_the_hash_of_its_cells_clean_transmitter_file(self):
        code, out = self.run_main()
        self.assertEqual(code, 0)
        bursts = [json.loads(line) for line in (out / "bursts.jsonl").read_text(encoding="utf-8").splitlines()]
        per_cell = {}
        for b in bursts:
            self.assertRegex(b["clean_sha256"], r"^[0-9a-f]{64}$")
            per_cell.setdefault(b["cell"], set()).add(b["clean_sha256"])
        self.assertEqual({cell: len(hashes) for cell, hashes in per_cell.items()}, {"600L-mod-5dB": 1, "300L-mod-1dB": 1})   # one clean file per cell, whatever the seed

    def test_a_cell_names_its_decoders(self):
        self.spec["decoders"].append({"name": "gov", "args": ["--engine", "siso"]})
        self.spec["cells"][0]["decoders"] = ["gov"]
        code, out = self.run_main()
        self.assertEqual(code, 0)
        bursts = [json.loads(line) for line in (out / "bursts.jsonl").read_text(encoding="utf-8").splitlines()]
        per_cell = {}
        for b in bursts:
            per_cell.setdefault(b["cell"], set()).add(b["decoder"])
        self.assertEqual(per_cell, {"600L-mod-5dB": {"gov"}, "300L-mod-1dB": {"prod", "gov"}})
        self.assertEqual(len(bursts), 4 * 1 + 4 * 2)

    def test_the_whole_block_reference_decoder_runs_beside_the_app_decoder_and_gets_no_payload_cap(self):
        (self.bin / tools.exe_name("m110_rx_decode")).write_bytes(b"fake m110_rx_decode")
        self.spec["tools"]["rx_decode"] = "m110_rx_decode"
        self.spec["maximum_payload_octets"] = 4096
        self.spec["decoders"].append({"name": "rx", "tool": "rx_decode", "args": ["--equalizer", "cir"]})
        self.spec["cells"][0]["decoders"] = ["rx"]
        code, out = self.run_main()
        self.assertEqual(code, 0)
        rx_calls = [c for c in self.calls if Path(c[0]).name.lower().startswith("m110_rx_decode")]
        app_calls = [c for c in self.calls if Path(c[0]).name.lower().startswith("m110_app_decode")]
        self.assertEqual((len(rx_calls), len(app_calls)), (4 + 4, 4))                        # the first cell decodes with rx only; the second with the app decoder and rx
        self.assertTrue(all(c[-2:] == ["--equalizer", "cir"] and "--maximum-payload-octets" not in c and "--single-burst" in c for c in rx_calls))
        self.assertTrue(all(c[-2:] == ["--maximum-payload-octets", "4096"] for c in app_calls))
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.assertIn("rx_decode", summary["tools"])

    def test_shards_partition_the_bursts_and_merge_back_to_the_unsplit_run(self):
        self.spec["decoders"].append({"name": "gov", "args": ["--engine", "siso"]})
        code, whole = self.run_main(out_name="whole")
        self.assertEqual(code, 0)
        dirs = []
        for index in (1, 2, 3):
            code, out = self.run_main("--shard", f"{index}/3", out_name=f"shard{index}")
            self.assertEqual(code, 0)
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["shard"], {"index": index, "count": 3, "bursts": len(summary["bursts"]) // 2})
            dirs.append(out)
        keys = [tuple(json.loads(line)[k] for k in ("cell", "seed", "decoder")) for d in dirs for line in (d / "bursts.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(keys), len(set(keys)))                       # disjoint
        merged_out = self.root / "merged"
        self.assertEqual(merge_shards.main(["--spec", str(self.spec_path), "--out", str(merged_out), *map(str, dirs)]), 0)
        merged = json.loads((merged_out / "summary.json").read_text(encoding="utf-8"))
        unsplit = json.loads((whole / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(merged["shard"], {"shards": 3})
        self.assertEqual(sorted(map(tuple, ([b["cell"], b["seed"], b["decoder"], b["exact"], b["bit_errors"]] for b in merged["bursts"]))),
                         sorted(map(tuple, ([b["cell"], b["seed"], b["decoder"], b["exact"], b["bit_errors"]] for b in unsplit["bursts"]))))
        order = lambda rows: sorted(rows, key=lambda row: (row["cell"], row["decoder"]))
        self.assertEqual(order(merged["cells"]), order(unsplit["cells"]))   # the cell rows come out the same, whichever way the bursts were produced
        self.assertTrue((merged_out / "summary.md").is_file())

    def test_merge_refuses_a_partial_or_mismatched_set(self):
        dirs = []
        for index in (1, 2, 3):
            code, out = self.run_main("--shard", f"{index}/3", out_name=f"shard{index}")
            self.assertEqual(code, 0)
            dirs.append(out)
        spec = str(self.spec_path)

        def merge(selected, name):
            return merge_shards.main(["--spec", spec, "--out", str(self.root / name), *map(str, selected)])
        self.assertEqual(merge(dirs[:2], "partial"), 2)                   # shard 3 missing
        self.assertFalse((self.root / "partial").exists())                # nothing written for a refused merge
        self.assertEqual(merge([dirs[0], dirs[1], dirs[1]], "twice"), 2)  # shard 2 twice
        # a shard made from another spec
        other = json.loads(Path(dirs[2], "summary.json").read_text(encoding="utf-8"))
        other["spec_sha256"] = "0" * 64
        tampered = self.root / "tampered"
        tampered.mkdir()
        (tampered / "summary.json").write_text(json.dumps(other), encoding="utf-8")
        (tampered / "bursts.jsonl").write_text(Path(dirs[2], "bursts.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(merge([dirs[0], dirs[1], tampered], "wrong-spec"), 2)
        # a shard missing one decode
        short = self.root / "short"
        short.mkdir()
        (short / "summary.json").write_text(Path(dirs[2], "summary.json").read_text(encoding="utf-8"), encoding="utf-8")
        lines = Path(dirs[2], "bursts.jsonl").read_text(encoding="utf-8").splitlines()
        (short / "bursts.jsonl").write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
        self.assertEqual(merge([dirs[0], dirs[1], short], "short-out"), 2)
        self.assertEqual(merge(dirs, "good"), 0)

    def test_list_with_a_shard_lists_only_that_slice(self):
        self.write_spec()
        with mock.patch.dict(os.environ, {"CAMPAIGN_BIN": str(self.bin)}), mock.patch("sys.stdout", new_callable=io.StringIO) as captured:
            self.assertEqual(run_offline.main(["--spec", str(self.spec_path), "--out", str(self.root / "o"), "--shard", "2/4", "--list"]), 0)
        self.assertIn("2 bursts (shard 2 of 4; the spec has 8)", captured.getvalue())
        self.assertEqual(run_offline.main(["--spec", str(self.spec_path), "--out", str(self.root / "o"), "--shard", "5/4", "--list"]), 2)

    def test_enforce_mode_fails_the_job_with_exit_1(self):
        self.spec["gates_mode"] = "enforce"
        code, out = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((out / "summary.json").read_text(encoding="utf-8"))["exit_code"], 1)

    def test_decoder_that_cannot_run_is_an_infrastructure_error_not_a_miss(self):
        # a tool failure surfaces as ToolError from tools.run in real runs; simulate it for one seed
        original = self.fake_run

        def flaky(command, timeout=None):
            if Path(str(command[0])).name.lower().startswith("m110_app_decode") and wavio.read_wav(command[1])[3][0] == 101:
                raise tools.ToolError("m110_app_decode: could not start")
            return original(command, timeout)
        self.write_spec()
        out = self.root / "out"
        with mock.patch.object(tools, "run", flaky), mock.patch.dict(os.environ, {"CAMPAIGN_BIN": str(self.bin)}):
            code = run_offline.main(["--spec", str(self.spec_path), "--out", str(out), "--jobs", "1"])
        self.assertEqual(code, 2)
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["infrastructure_errors"], 2)   # seed 101 in both cells

    def test_missing_tool_and_bad_spec_exit_2(self):
        (self.bin / tools.exe_name("pathsim")).unlink()
        code, _ = self.run_main()
        self.assertEqual(code, 2)
        self.spec["cells"][0]["rate"] = "9"
        (self.bin / tools.exe_name("pathsim")).write_bytes(b"x")
        code, _ = self.run_main()
        self.assertEqual(code, 2)

    def test_expected_sha256_mismatch_is_refused(self):
        self.spec["tools"]["expect_sha256"] = {"decode": "0" * 64}
        code, _ = self.run_main()
        self.assertEqual(code, 2)

    def test_list_mode_runs_nothing(self):
        self.write_spec()
        with mock.patch.object(tools, "run", self.fake_run):
            self.assertEqual(run_offline.main(["--spec", str(self.spec_path), "--out", str(self.root / "o"), "--list"]), 0)
        self.assertEqual(self.calls, [])

    def test_trust_gate_main_reports_identical_and_differences(self):
        self.write_spec()
        # a reference recorded from this fake toolchain: the gate must call it identical, then differ when one expectation is changed
        with mock.patch.object(tools, "run", self.fake_run), mock.patch.dict(os.environ, {"CAMPAIGN_BIN": str(self.bin)}):
            self.assertEqual(run_offline.main(["--spec", str(self.spec_path), "--out", str(self.root / "ref"), "--jobs", "1"]), 0)
            summary_path = self.root / "ref" / "summary.json"
            reference = make_trust_reference.build(json.loads(summary_path.read_text(encoding="utf-8")), per_cell=2, golden=1)
            reference_path = self.root / "reference.json"
            reference_path.write_text(json.dumps(reference), encoding="utf-8")
            args = ["--spec", str(self.spec_path), "--reference", str(reference_path), "--out", str(self.root / "gate"), "--jobs", "1"]
            self.assertEqual(trust_gate.main(args), 0)
            reference["bursts"][0]["render_sha256"] = "f" * 64
            reference_path.write_text(json.dumps(reference), encoding="utf-8")
            self.assertEqual(trust_gate.main(args), 1)
        result = json.loads((self.root / "gate" / "trust-gate.json").read_text(encoding="utf-8"))
        self.assertFalse(result["summary"]["identical"])
        self.assertEqual(result["summary"]["renders_identical"], len(reference["bursts"]) - 1)
        self.assertTrue((self.root / "gate" / "trust-gate.md").is_file())


if __name__ == "__main__":
    unittest.main()
