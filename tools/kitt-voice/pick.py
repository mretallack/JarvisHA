#!/usr/bin/env python3
"""Pick the KITT voice out of the segmented corpus.

Reads every data/segments/<episode>.jsonl (utterance text + a 192-number
speaker fingerprint), groups the utterances by voice, and writes one preview
clip per group so a human can listen and confirm which group is KITT.

    python3 pick.py                 # cluster everything, write previews
    python3 pick.py --clips N       # utterances per preview clip (default 8)

Output: data/clips/preview-speaker-<n>.wav  plus a printed summary.
"""

from __future__ import annotations

import argparse
import json
import os
import wave
from collections import defaultdict
from pathlib import Path

import numpy as np

HOME = Path(os.environ.get("KITT_HOME", "/home/mark/kitt-voice"))
SEGS = HOME / "data" / "segments"
WAV16 = HOME / "data" / "wav16"
CLIPS = HOME / "data" / "clips"
SAMPLE_RATE = 16000


def load_rows() -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple] = set()
    for path in sorted(SEGS.glob("*.jsonl")):
        for line in path.open():
            r = json.loads(line)
            if not (r.get("emb") and r.get("text")):
                continue
            key = (r["episode"], round(r["start"], 2), r["text"][:40])
            if key in seen:
                continue
            seen.add(key)
            rows.append(r)
    return rows


def median_f0(samples: np.ndarray, sr: int = SAMPLE_RATE) -> float:
    """Crude autocorrelation pitch, median over voiced frames. 0 = unvoiced."""
    frame = int(0.04 * sr)
    hop = int(0.02 * sr)
    lo, hi = int(sr / 300), int(sr / 70)   # 70-300 Hz search range
    vals = []
    for start in range(0, max(0, len(samples) - frame), hop):
        x = samples[start:start + frame]
        if np.sqrt(np.mean(x ** 2)) < 0.01:
            continue
        x = x - x.mean()
        ac = np.correlate(x, x, mode="full")[len(x) - 1:]
        if ac[0] <= 0:
            continue
        ac = ac / ac[0]
        seg = ac[lo:hi]
        if len(seg) == 0:
            continue
        k = int(np.argmax(seg)) + lo
        if ac[k] > 0.3:
            vals.append(sr / k)
    return float(np.median(vals)) if vals else 0.0


def read_slice(episode: str, start: float, end: float) -> np.ndarray | None:
    path = WAV16 / f"{episode}.wav"
    if not path.exists():
        return None
    with wave.open(str(path), "rb") as w:
        w.setpos(int(start * SAMPLE_RATE))
        data = np.frombuffer(w.readframes(int((end - start) * SAMPLE_RATE)), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


def write_wav(path: Path, samples: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=30.0, help="max length of each preview clip")
    ap.add_argument("--threshold", type=float, default=0.7,
                    help="cosine distance for two utterances to count as one voice")
    ap.add_argument("--min-utt", type=int, default=40,
                    help="smallest group to treat as a real voice (not a stray line)")
    args = ap.parse_args(argv)

    rows = load_rows()
    if not rows:
        print("no segmented utterances yet")
        return 1

    emb = np.array([r["emb"] for r in rows], dtype=np.float32)
    emb /= np.maximum(np.linalg.norm(emb, axis=1, keepdims=True), 1e-9)

    from scipy.cluster.hierarchy import fcluster, linkage
    z = linkage(emb, method="average", metric="cosine")
    labels = fcluster(z, t=args.threshold, criterion="distance")
    print(f"{len(rows)} utterances -> {len(set(labels))} voices "
          f"(cosine threshold {args.threshold})")

    groups: dict[int, list[dict]] = defaultdict(list)
    for r, lab in zip(rows, labels):
        groups[int(lab)].append(r)

    CLIPS.mkdir(parents=True, exist_ok=True)

    hints = ["michael", "kitt", "affirmative", "sensor", "scanner", "turbo",
             "compute", "i'm afraid", "my scanner", "negative", "my sensors"]

    def duration(lab: int) -> float:
        return sum(r["end"] - r["start"] for r in groups[lab])

    def kitty(lab: int) -> float:
        """How KITT-like a group's wording is. 'Michael' is the strongest tell:
        KITT addresses Michael constantly, and few other speakers do. A line
        that OPENS with 'Michael' counts double -- that is how KITT answers."""
        total = 0.0
        for r in groups[lab]:
            t = r["text"].lower()
            total += sum(t.count(h) for h in hints)
            if t.strip().startswith("michael"):
                total += 2
        return total

    def score(lab: int) -> float:
        """KITT-ish words per minute, among groups big enough to be a real
        character. A tiny group is ignored: one stray line that happens to say
        'Michael' is not a voice."""
        if len(groups[lab]) < args.min_utt or duration(lab) < 3.0:
            return 0.0
        return kitty(lab) / duration(lab)

    ranked = sorted(groups.items(), key=lambda kv: (-score(kv[0]), -duration(kv[0])))
    if not any(score(lab) for lab, _ in ranked):
        ranked = sorted(groups.items(), key=lambda kv: -duration(kv[0]))

    for rank, (lab, items) in enumerate(ranked[:6]):
        total = sum(r["end"] - r["start"] for r in items)
        longest = sorted(items, key=lambda r: -(r["end"] - r["start"]))
        pitch = [median_f0(read_slice(r["episode"], r["start"], r["end"]))
                 for r in longest[:3]]
        pitch = [p for p in pitch if p]
        print(f"\n--- voice {rank} (group {lab}) -------------------------")
        print(f"    {len(items)} utterances, {total / 60:.1f} min of speech, "
              f"kitt-words {kitty(lab)}" + (f", median pitch {np.median(pitch):.0f} Hz" if pitch else ""))
        for r in longest[:4]:
            print(f"      {r['episode'][-18:]} {r['start']:7.1f}  {r['text'][:78]}")

        # preview clip: the longest utterances, up to --seconds of speech
        parts: list[np.ndarray] = []
        acc = 0.0
        for r in longest:
            if acc >= args.seconds:
                break
            s = read_slice(r["episode"], r["start"], r["end"])
            if s is None or len(s) == 0:
                continue
            parts.append(s)
            parts.append(np.zeros(int(0.35 * SAMPLE_RATE), dtype=np.float32))
            acc += r["end"] - r["start"]
        if parts:
            out = CLIPS / f"preview-voice{rank}.wav"
            write_wav(out, np.concatenate(parts))
            print(f"    preview -> {out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
