# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Unit tests for the recorded-run stall check (tests/campaign/lib/recording.py and tests/campaign/board/analyze_recording.py) with synthetic data: two short card files played by a
fake board schedule into a recording with silence between them, a known timestamp-only gap that lost nothing (residual 0), 480 frames removed (step of 480), the +-1 LSB differences the
Windows audio engine adds, and the 480-frame offset between a device position and a recorded frame. Standard library only.

    python3 -m unittest discover -s tests -p 'test_campaign*.py' -v
"""

from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path


CAMPAIGN_ROOT = Path(__file__).resolve().parent / "campaign"
sys.path.insert(0, str(CAMPAIGN_ROOT))
sys.path.insert(0, str(CAMPAIGN_ROOT / "board"))
sys.dont_write_bytecode = True

import analyze_recording  # noqa: E402
import rollup  # noqa: E402
from lib import recording as rc, wavio  # noqa: E402

FS = rc.FS
PITCH = 4 * FS               # the fake board starts an item every 4 s of stream
CARD_FRAMES = int(1.6 * FS)  # the card; the rest of the slot is silence
LEAD = 5000                  # silence before the first card in the recording
FIRST_INDEX = 123456         # the board's stream position of item 0


def card_samples(seed: int, frames: int = CARD_FRAMES) -> list[int]:
    rng = random.Random(seed)
    return [rng.randint(-3000, 3000) for _ in range(frames)]


class RecordedRun(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cards_dir = self.root / "cards"
        self.cards_dir.mkdir()
        self.cards = [card_samples(1), card_samples(2), card_samples(3)]
        for index, samples in enumerate(self.cards):
            # PCM24 card = the 16-bit stream samples << 8 (what wav_to_card writes for a 16-bit render)
            wavio.write_wav(self.cards_dir / f"C{index}.WAV", FS, [s << 8 for s in samples], width=3)

    def build(self, remove_at: dict[int, tuple[int, int]] | None = None, lsb_noise: int = 0, seed: int = 9) -> list[int]:
        """The recording: LEAD silence, then each card at its scheduled start; remove_at = {item: (card sample, frames)} drops frames out of that item's stream and shifts everything after it."""
        remove_at = remove_at or {}
        rng = random.Random(seed)
        out = [0] * LEAD
        lost = 0
        for index, samples in enumerate(self.cards):
            start = LEAD + index * PITCH - lost
            out.extend([0] * (start - len(out)))
            if index in remove_at:
                at, count = remove_at[index]
                samples = samples[:at] + samples[at + count:]
                lost += count
            chunk = list(samples)
            for _ in range(lsb_noise):
                chunk[rng.randrange(len(chunk))] += rng.choice((-1, 1))
            out.extend(chunk)
        out.extend([0] * (LEAD + len(self.cards) * PITCH + 2 * FS - len(out) - lost))
        return out

    def write_run(self, recording: list[int], out_text: str = "", err_text: str = "") -> Path:
        run = self.root / "run"
        run.mkdir(exist_ok=True)
        wavio.write_wav(run / "recording.wav", FS, recording)
        blocks = [{"block": {"item": i, "label": f"X{i}", "file": f"C{i}.WAV", "uac_play_first_frame_index": FIRST_INDEX + i * PITCH, "uac_play_file_frames": CARD_FRAMES}} for i in range(len(self.cards))]
        (run / "blocks.jsonl").write_text("\n".join(json.dumps(b) for b in blocks) + "\n", encoding="utf-8")
        (run / "smoke.out").write_text(out_text, encoding="utf-8")
        (run / "smoke.err").write_text(err_text, encoding="utf-8")
        return run

    @staticmethod
    def gap_texts(frame: int, timing_gap: int, packet: int = 480):
        out = f"gap 1 at recorded frame {frame} (estimate {timing_gap} frames)\nrecording runs/x/recording.wav: 1 frames\n"
        err = (f"host: WASAPI capture gap evidence: discontinuity=0 position_reset=0 position_gap=0 timing_gap={timing_gap} frames; "
               f"packet {packet} frames at position {frame + packet}, QPC 7347399169269, timestamp_valid=1\n")
        return out, err


class ContinuityTests(RecordedRun):
    def test_card_conversion_takes_the_top_16_bits(self):
        samples = [0, 1, -1, 32767, -32768, 1234, -4321]
        wavio.write_wav(self.root / "c.wav", FS, [s << 8 for s in samples], width=3)
        raw = rc.card_to_16bit(self.root / "c.wav")
        self.assertEqual(wavio.read_wav(self.root / "c.wav")[3], [s << 8 for s in samples])
        self.assertEqual([int.from_bytes(raw[i: i + 2], "little", signed=True) for i in range(0, len(raw), 2)], samples)

    def test_clean_recording_has_residual_zero_for_every_item(self):
        run = self.write_run(self.build())
        items = rc.continuity(rc.read_recording(run / "recording.wav"), rc.read_journal(run), self.cards_dir)
        self.assertTrue(all(i["located"] for i in items))
        self.assertEqual([i["residual"] for i in items], [0, 0, 0])
        self.assertEqual([i["slip_inside"] for i in items], [0, 0, 0])
        self.assertEqual(rc.residual_steps(items), [])
        self.assertEqual(items[1]["start"], LEAD + PITCH)

    def test_the_engines_plus_minus_one_lsb_differences_do_not_hide_an_item(self):
        run = self.write_run(self.build(lsb_noise=200))
        items = rc.continuity(rc.read_recording(run / "recording.wav"), rc.read_journal(run), self.cards_dir)
        self.assertTrue(all(i["located"] and i["residual"] == 0 for i in items))

    def test_480_frames_removed_between_two_items_is_a_step_of_480(self):
        # frames lost in the stream before item 1: model it as removed from item 0's tail silence, so item 0 is intact and item 1 and 2 start 480 earlier
        recording = self.build()
        del recording[LEAD + CARD_FRAMES + 100: LEAD + CARD_FRAMES + 100 + 480]
        run = self.write_run(recording)
        items = rc.continuity(rc.read_recording(run / "recording.wav"), rc.read_journal(run), self.cards_dir)
        self.assertEqual([i["residual"] for i in items], [0, -480, -480])
        self.assertEqual(rc.residual_steps(items), [(0, 1, -480)])
        self.assertEqual([i["slip_inside"] for i in items], [0, 0, 0])

    def test_480_frames_removed_inside_an_item_shows_inside_and_as_a_step(self):
        run = self.write_run(self.build(remove_at={1: (40000, 480)}))
        items = rc.continuity(rc.read_recording(run / "recording.wav"), rc.read_journal(run), self.cards_dir)
        self.assertEqual([i["residual"] for i in items], [0, 0, -480])
        self.assertEqual([i["slip_inside"] for i in items], [0, -480, 0])
        self.assertEqual(rc.residual_steps(items), [(1, 2, -480)])
        self.assertTrue(items[1]["inconsistent"])

    def test_missing_card_in_the_recording_is_an_error(self):
        run = self.write_run([0] * (LEAD + 3 * PITCH))
        with self.assertRaises(rc.RecordingError):
            rc.continuity(rc.read_recording(run / "recording.wav"), rc.read_journal(run), self.cards_dir)


class EventTests(RecordedRun):
    def test_observer_lines_are_parsed_and_position_maps_to_the_recorded_frame(self):
        out, err = self.gap_texts(frame=703200, timing_gap=125)
        err += "host: WASAPI capture timestamp jitter: 97 frames ahead with a continuous position at 77130240 (not a gap)\n"
        events = rc.parse_events(out, err)
        self.assertEqual([e["kind"] for e in events], ["gap", "jitter"])
        self.assertEqual((events[0]["frame"], events[0]["estimate"], events[0]["timing_gap"], events[0]["position"], events[0]["flags"]), (703200, 125, 125, 703680, [0, 0, 0]))
        self.assertEqual(events[0]["position"] - events[0]["frame"], 480)          # device position minus the packet size = the recorded frame
        self.assertEqual((events[1]["frame"], events[1]["position"], events[1]["timing_gap"]), (77130240 - 480, 77130240, 97))

    def test_a_97_frame_timestamp_gap_that_lost_nothing_shows_no_lag_change(self):
        frame = LEAD + 40000                                   # inside item 0's burst
        out, err = self.gap_texts(frame, 97)
        run = self.write_run(self.build(lsb_noise=100), out, err)
        rec = rc.read_recording(run / "recording.wav")
        items = rc.continuity(rec, rc.read_journal(run), self.cards_dir)
        event = rc.align_event(rec, items, self.cards_dir, rc.parse_events(out, err)[0])
        self.assertEqual((event["item"], event["offset_s"]), (0, round(40000 / FS, 2)))
        self.assertEqual((event["lag_before"], event["lag_after"], event["slip"]), (0, 0, 0))
        self.assertIn("no lag change", event["verdict"])
        self.assertEqual(rc.bracket(items, {"frame": frame}), {"before": 0, "after": 1, "net_step": 0})

    def test_480_frames_lost_at_the_gap_show_as_a_lag_change_of_minus_480(self):
        frame = LEAD + 40000
        out, err = self.gap_texts(frame, 480)
        run = self.write_run(self.build(remove_at={0: (40000, 480)}), out, err)
        rec = rc.read_recording(run / "recording.wav")
        items = rc.continuity(rec, rc.read_journal(run), self.cards_dir)
        event = rc.align_event(rec, items, self.cards_dir, rc.parse_events(out, err)[0])
        self.assertEqual((event["lag_before"], event["lag_after"], event["slip"]), (0, -480, -480))
        self.assertIn("-480 frames lost", event["verdict"])
        self.assertEqual(rc.bracket(items, {"frame": frame})["net_step"], -480)

    def test_a_gap_in_the_silence_between_items_is_bracketed_by_the_continuity_step(self):
        silent = LEAD + CARD_FRAMES + 1000
        # nothing lost: the bracketing items agree
        out, err = self.gap_texts(silent, 97)
        run = self.write_run(self.build(), out, err)
        rec = rc.read_recording(run / "recording.wav")
        items = rc.continuity(rec, rc.read_journal(run), self.cards_dir)
        event = rc.align_event(rec, items, self.cards_dir, rc.parse_events(out, err)[0])
        self.assertIsNone(event["item"])
        self.assertEqual(rc.bracket(items, event), {"before": 0, "after": 1, "net_step": 0})
        # 480 frames lost in that silence: nothing to align, but the bracket shows the step
        recording = self.build()
        del recording[silent: silent + 480]
        run = self.write_run(recording, out, err)
        rec = rc.read_recording(run / "recording.wav")
        items = rc.continuity(rec, rc.read_journal(run), self.cards_dir)
        self.assertEqual(rc.bracket(items, {"frame": silent})["net_step"], -480)

    def test_an_event_before_the_first_item_cannot_be_bracketed(self):
        run = self.write_run(self.build())
        items = rc.continuity(rc.read_recording(run / "recording.wav"), rc.read_journal(run), self.cards_dir)
        self.assertIsNone(rc.bracket(items, {"frame": 100}))


class CommandLineTests(RecordedRun):
    def run_cli(self, run: Path):
        return analyze_recording.main(["--run", str(run), "--cards", str(self.cards_dir), "--out", str(self.root / "out")])

    def test_clean_run_exits_0_and_writes_a_rollup_compatible_summary(self):
        out, err = self.gap_texts(LEAD + 40000, 97)
        run = self.write_run(self.build(lsb_noise=50), out, err)
        self.assertEqual(self.run_cli(run), 0)
        summary = json.loads((self.root / "out" / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["schema"], "campaign.summary/1")
        rows = {row["cell"]: row for row in summary["cells"]}
        self.assertEqual((rows["recording-continuity"]["exact"], rows["recording-continuity"]["n"]), (3, 3))
        self.assertEqual((rows["recording-gaps"]["exact"], rows["recording-gaps"]["n"]), (1, 1))
        self.assertEqual(rollup.load(self.root / "out" / "summary.json")["name"], "run")
        self.assertIn("no lag change: no audio lost or inserted", (self.root / "out" / "summary.md").read_text(encoding="utf-8"))

    def test_lost_frames_exit_1_and_are_named(self):
        out, err = self.gap_texts(LEAD + 40000, 480)
        run = self.write_run(self.build(remove_at={0: (40000, 480)}), out, err)
        self.assertEqual(self.run_cli(run), 1)
        summary = json.loads((self.root / "out" / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["residual_steps"], [[0, 1, -480]])
        self.assertEqual(summary["events"][0]["slip"], -480)
        rows = {row["cell"]: row for row in summary["cells"]}
        self.assertEqual(rows["recording-continuity"]["exact"], 0)         # item 0 slips inside, items 1 and 2 start 480 frames early
        self.assertIn("-480", (self.root / "out" / "summary.md").read_text(encoding="utf-8"))

    def test_missing_files_exit_2(self):
        self.assertEqual(analyze_recording.main(["--run", str(self.root / "nowhere"), "--cards", str(self.cards_dir), "--out", str(self.root / "o")]), 2)

    def test_compare_two_recorded_runs_with_rollup(self):
        run_a = self.write_run(self.build())
        analyze_recording.main(["--run", str(run_a), "--cards", str(self.cards_dir), "--out", str(self.root / "a")])
        analyze_recording.main(["--run", str(run_a), "--cards", str(self.cards_dir), "--out", str(self.root / "b")])
        a = rollup.load(self.root / "a" / "summary.json")
        b = rollup.load(self.root / "b" / "summary.json")
        self.assertEqual(rollup.compare([a, b], ["A", "B"])["differences"], [])


if __name__ == "__main__":
    unittest.main()
