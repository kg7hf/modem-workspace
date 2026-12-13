# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Paul R. Decker

"""Analysis of a recorded board run: is the captured stream continuous, and did a capture gap lose audio? Standard library only.

The board plays card files at exactly known USB stream positions (uac_play_first_frame_index in its block journal), and the recording observer writes the whole captured stream to a
16-bit mono 48 kHz WAV. The captured samples equal the top 16 bits of the card's samples except for isolated +-1 LSB differences (the Windows audio engine's own conversion), so a card is
found in the recording by exact matching of short snippets (bytes.find), several per item, and an item's position is the consensus of the snippets that matched.

  continuity   For item k the residual is (recorded start of k) - (recorded start of 0 + first_frame_index[k] - first_frame_index[0]). A residual that is the same for every item means nothing was
               lost or inserted between them; a step of N between two items means N frames were lost (negative) or inserted (positive) in between, whether or not anything was playing there.
               Snippets spread over one item that disagree with each other place a loss INSIDE the item (to the snippet spacing, about 0.7 s).
  gaps         For each gap or jitter event the observer logged (recorded frame F) the lag of the card against the recording is measured in 0.25 s windows from 3 s before to 3 s after F.
               Equal lags on both sides = no audio lost; a different lag = frames lost or inserted at F.

Device positions and recorded frames differ by the packet size (the evidence line says 'packet 480 frames at position P' and the matching 'gap N at recorded frame F' has F = P - 480).
"""
from __future__ import annotations

import json
import re
import wave
from collections import Counter
from pathlib import Path

FS = 48000
SNIPPET_FRAMES = 32
SEARCH_FRAMES = 9600          # +-200 ms
WINDOW_FRAMES = 12000         # 0.25 s
ITEM_SNIPPETS = 24            # per item: spacing about 0.6 s over a 15 s burst
WINDOW_SNIPPETS = 3
DEFAULT_PACKET_FRAMES = 480

GAP_LINE = re.compile(r"gap (\d+) at recorded frame (\d+) \(estimate (\d+) frames\)")
EVIDENCE = re.compile(r"capture gap evidence: discontinuity=(\d+) position_reset=(\d+) position_gap=(\d+) timing_gap=(\d+) frames; packet (\d+) frames at position (\d+), QPC (\d+), timestamp_valid=(\d+)")
JITTER = re.compile(r"capture timestamp jitter: (\d+) frames ahead with a continuous position at (\d+)")


class RecordingError(ValueError):
    pass


# ---- samples -----------------------------------------------------------------------------------------------------------------------------------------------------------------------
def read_recording(path: str | Path) -> bytes:
    """The raw little-endian 16-bit samples of a mono 48 kHz recording."""
    with wave.open(str(path), "rb") as handle:
        if (handle.getsampwidth(), handle.getnchannels(), handle.getframerate()) != (2, 1, FS):
            raise RecordingError(f"{path}: the recording must be 16-bit mono {FS} Hz")
        return handle.readframes(handle.getnframes())


def card_to_16bit(path: str | Path) -> bytes:
    """A card file (mono PCM24 or PCM16, 48 kHz) as the raw 16-bit samples the board streams: the top 16 bits of each sample."""
    with wave.open(str(path), "rb") as handle:
        width, channels, rate = handle.getsampwidth(), handle.getnchannels(), handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    if channels != 1 or rate != FS:
        raise RecordingError(f"{path}: expected a mono {FS} Hz card")
    if width == 2:
        return raw
    if width != 3:
        raise RecordingError(f"{path}: {8 * width}-bit cards are not supported")
    out = bytearray(2 * (len(raw) // 3))
    out[0::2] = raw[1::3]       # middle byte of each 24-bit sample
    out[1::2] = raw[2::3]       # high byte
    return bytes(out)


def active_region(card: bytes) -> tuple[int, int]:
    """First and last sample (index, exclusive end) with a non-zero value; (0, 0) for a silent card."""
    first = next((i for i in range(0, len(card), 2) if card[i] or card[i + 1]), None)
    if first is None:
        return 0, 0
    last = next(i for i in range(len(card) - 2, -1, -2) if card[i] or card[i + 1])
    return first // 2, last // 2 + 1


# ---- snippet matching -------------------------------------------------------------------------------------------------------------------------------------------------------------
def usable_snippet(card: bytes, sample: int) -> bytes | None:
    """The snippet at a card sample, or None when it is too uniform to be found unambiguously (silence, DC)."""
    chunk = card[2 * sample: 2 * (sample + SNIPPET_FRAMES)]
    if len(chunk) != 2 * SNIPPET_FRAMES:
        return None
    return chunk if len({chunk[i: i + 2] for i in range(0, len(chunk), 2)}) >= 8 else None


def find_lag(rec: bytes, snippet: bytes, expected_frame: int, search: int = SEARCH_FRAMES) -> int | None:
    """lag = (position of the snippet in the recording) - expected_frame, searching +-search frames; None when absent or not unique."""
    lo = max(0, 2 * (expected_frame - search))
    hi = min(len(rec), 2 * (expected_frame + search + SNIPPET_FRAMES))
    position = rec.find(snippet, lo, hi)
    while position != -1 and position % 2:
        position = rec.find(snippet, position + 1, hi)
    if position == -1:
        return None
    again = rec.find(snippet, position + 2, hi)
    while again != -1 and again % 2:
        again = rec.find(snippet, again + 1, hi)
    if again != -1:
        return None
    return position // 2 - expected_frame


def snippet_lags(card: bytes, rec: bytes, start: int, samples: list[int], search: int = SEARCH_FRAMES) -> list[tuple[int, int | None]]:
    """For each card sample index: the lag of that snippet against the recording when the card starts at recorded frame `start`."""
    out = []
    for sample in samples:
        snippet = usable_snippet(card, sample)
        out.append((sample, None if snippet is None else find_lag(rec, snippet, start + sample, search)))
    return out


def consensus(lags: list[int | None]) -> tuple[int | None, int, int]:
    """(most common lag, snippets agreeing with it, snippets that matched at all)."""
    found = [lag for lag in lags if lag is not None]
    if not found:
        return None, 0, 0
    lag, count = Counter(found).most_common(1)[0]
    return lag, count, len(found)


def spread_samples(card: bytes, count: int) -> list[int]:
    first, end = active_region(card)
    if end - first < SNIPPET_FRAMES * 4:
        return []
    step = (end - first - SNIPPET_FRAMES) / count
    return [first + int(step * (i + 0.5)) for i in range(count)]


# ---- locating items --------------------------------------------------------------------------------------------------------------------------------------------------------------
def locate_first(card: bytes, rec: bytes, coarse_frames: int) -> int | None:
    """Recorded frame where the first card starts: its snippets are searched over the first `coarse_frames` of the recording."""
    votes = Counter()
    for sample in spread_samples(card, 12):
        snippet = usable_snippet(card, sample)
        if snippet is None:
            continue
        position = rec.find(snippet, 0, min(len(rec), 2 * (coarse_frames + sample + SNIPPET_FRAMES)))
        while position != -1 and position % 2:
            position = rec.find(snippet, position + 1, min(len(rec), 2 * (coarse_frames + sample + SNIPPET_FRAMES)))
        if position != -1:
            votes[position // 2 - sample] += 1
    if not votes:
        return None
    start, count = votes.most_common(1)[0]
    return start if count >= 2 else None


def read_journal(run: Path) -> list[dict]:
    """The board's result blocks in item order."""
    blocks = [json.loads(line)["block"] for line in (run / "blocks.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    blocks.sort(key=lambda b: b["item"])
    return blocks


def continuity(rec: bytes, blocks: list[dict], cards: Path, coarse_seconds: float = 60.0) -> list[dict]:
    """One record per item: located, residual against the board schedule, snippet agreement, active region. A residual of 0 for every item = nothing lost or inserted."""
    if not blocks:
        raise RecordingError("the journal has no result blocks")
    first_card = card_to_16bit(cards / blocks[0]["file"])
    start0 = locate_first(first_card, rec, int(coarse_seconds * FS))
    if start0 is None:
        raise RecordingError("the first card was not found in the first minute of the recording")
    first_index = int(blocks[0]["uac_play_first_frame_index"])
    items = []
    for block in blocks:
        card = card_to_16bit(cards / block["file"])
        scheduled = start0 + int(block["uac_play_first_frame_index"]) - first_index
        samples = spread_samples(card, ITEM_SNIPPETS)
        pairs = snippet_lags(card, rec, scheduled, samples)
        found = [lag for _, lag in pairs if lag is not None]
        located = len(found) >= 3
        # the residual of an item is the lag where it STARTS (median of its first three matching snippets); the lag where it ends (last three) shows a loss or insertion inside it
        lag = sorted(found[:3])[len(found[:3]) // 2] if located else None
        end_lag = sorted(found[-3:])[len(found[-3:]) // 2] if located else None
        item = {"item": block["item"], "label": block.get("label"), "file": block["file"], "scheduled_start": scheduled, "snippets": len(samples), "matched": len(found),
                "residual": lag, "end_residual": end_lag, "slip_inside": None if not located else end_lag - lag, "located": located, "frames": len(card) // 2, "active": list(active_region(card))}
        item["start"] = scheduled + lag if located else None
        item["inconsistent"] = [(sample, l) for sample, l in pairs if l is not None and located and l != lag]
        items.append(item)
    return items


def residual_steps(items: list[dict]) -> list[tuple[int, int, int]]:
    """(item before, item after, step) wherever the residual (the lag at the start of the item) changes between consecutive located items; a loss inside the earlier item shows here too."""
    known = [i for i in items if i["located"]]
    return [(known[n - 1]["item"], known[n]["item"], known[n]["residual"] - known[n - 1]["residual"]) for n in range(1, len(known)) if known[n]["residual"] != known[n - 1]["residual"]]


# ---- observer output -------------------------------------------------------------------------------------------------------------------------------------------------------------
def parse_events(out_text: str, err_text: str) -> list[dict]:
    """Gaps the observer declared ('gap N at recorded frame F' on stdout, paired in order with the evidence lines on stderr) and the timestamp-jitter lines it logged."""
    evidence = [m for m in (EVIDENCE.search(line) for line in err_text.splitlines()) if m]
    events = []
    for number, m in enumerate(m for m in (GAP_LINE.search(line) for line in out_text.splitlines()) if m):
        e = evidence[number] if number < len(evidence) else None
        events.append({"kind": "gap", "n": int(m.group(1)), "frame": int(m.group(2)), "estimate": int(m.group(3)), "timing_gap": int(e.group(4)) if e else None,
                       "flags": [int(x) for x in e.groups()[:3]] if e else None, "position": int(e.group(6)) if e else None, "qpc": int(e.group(7)) if e else None})
    for line in err_text.splitlines():
        m = JITTER.search(line)
        if m:
            events.append({"kind": "jitter", "n": len([x for x in events if x["kind"] == "jitter"]) + 1, "frame": int(m.group(2)) - DEFAULT_PACKET_FRAMES, "estimate": int(m.group(1)),
                           "timing_gap": int(m.group(1)), "flags": [0, 0, 0], "position": int(m.group(2)), "qpc": None})
    return events


def align_event(rec: bytes, items: list[dict], cards: Path, event: dict, seconds: int = 3) -> dict:
    """Item and offset of an event, and the lag of the card against the recording before and after it."""
    frame = event["frame"]
    inside = [i for i in items if i["located"] and i["start"] <= frame < i["start"] + i["frames"]]
    result = dict(event)
    if not inside:
        result.update({"item": None, "verdict": "between items or outside the playlist: nothing playing, see the continuity step across it", "windows": []})
        return result
    item = inside[0]
    card = card_to_16bit(cards / item["file"])
    first, end = active_region(card)
    index = frame - item["start"]
    result.update({"item": item["item"], "label": item["label"], "card_sample": index, "offset_s": round(index / FS, 2), "in_active_region": first <= index < end})
    windows = []
    for k in range(-seconds * 4, seconds * 4):
        c0 = index + k * WINDOW_FRAMES
        if c0 < first or c0 + WINDOW_FRAMES > end:
            continue
        samples = [c0 + int(WINDOW_FRAMES * (j + 0.5) / WINDOW_SNIPPETS) - SNIPPET_FRAMES // 2 for j in range(WINDOW_SNIPPETS)]
        lag, agree, matched = consensus([p[1] for p in snippet_lags(card, rec, item["start"], samples)])
        windows.append({"offset_s": k * 0.25, "card_sample": c0, "lag": lag, "matched": matched})
    before = sorted(w["lag"] for w in windows if w["offset_s"] < 0 and w["lag"] is not None)
    after = sorted(w["lag"] for w in windows if w["offset_s"] >= 0 and w["lag"] is not None)
    lag_before = before[len(before) // 2] if before else None
    lag_after = after[len(after) // 2] if after else None
    result["windows"] = windows
    result["lag_before"], result["lag_after"] = lag_before, lag_after
    if lag_before is None or lag_after is None:
        result["verdict"] = "no usable signal on one side of the event (silence in the card): see the continuity step across it"
    elif lag_before == lag_after:
        result["verdict"] = "no lag change: no audio lost or inserted"
    else:
        result["verdict"] = f"lag changes from {lag_before} to {lag_after}: {lag_after - lag_before:+d} frames lost (-) or inserted (+)"
    result["slip"] = None if lag_before is None or lag_after is None else lag_after - lag_before
    return result


def bracket(items: list[dict], event: dict) -> dict | None:
    """The located items whose starts bracket an event and the net residual step between those starts (covers events in silence and inside items); None before the first or after the last item."""
    located = [i for i in items if i["located"]]
    before = [i for i in located if i["start"] <= event["frame"]]
    after = [i for i in located if i["start"] > event["frame"]]
    if not before or not after:
        return None
    b, a = before[-1], after[0]
    return {"before": b["item"], "after": a["item"], "net_step": a["residual"] - b["residual"]}


# ---- summary ---------------------------------------------------------------------------------------------------------------------------------------------------------------------
def summary_records(items: list[dict], events: list[dict]) -> list[dict]:
    """campaign.summary-style burst records, so rollup.py can compare runs: cell 'recording-continuity' per item (exact = residual 0 with all snippets agreeing; bit_errors = |residual|),
    cell 'recording-gaps' per gap or jitter event (exact = no slip; bit_errors = |slip|, or the net bracket step when only that is measurable)."""
    records = []
    for item in items:
        ok = item["located"] and item["residual"] == 0 and item["slip_inside"] == 0 and not item["inconsistent"]
        errors = item["frames"] if not item["located"] else abs(item["residual"]) + abs(item["slip_inside"])
        records.append({"cell": "recording-continuity", "decoder": "recording", "seed": item["item"], "exact": bool(ok), "bytes": item["matched"], "bit_errors": errors,
                        "missing_bytes": 0 if item["located"] else 1, "extra_bytes": len(item["inconsistent"]), "label": item["label"]})
    for event in events:
        slip = event.get("slip")
        step = (event.get("bracket") or {}).get("net_step")
        measured = slip if slip is not None else step
        records.append({"cell": "recording-gaps", "decoder": "recording", "seed": (1000 if event["kind"] == "jitter" else 0) + event["n"], "exact": measured == 0 and (event.get("slip") in (0, None)), "bytes": 0,
                        "bit_errors": abs(measured) if measured is not None else 0, "missing_bytes": 1 if measured is None else 0, "extra_bytes": 0, "kind": event["kind"], "item": event.get("item"), "verdict": event["verdict"]})
    return records
