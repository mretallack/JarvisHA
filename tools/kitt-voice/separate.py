#!/usr/bin/env python3
"""Separate KITT from Michael by seeding the split with the script itself.

Blind clustering over the whole corpus is too noisy: short lines carry music
and engine noise, so one voice shatters into hundreds of fragments and KITT
and Michael end up in the same group.

The dialogue gives a far stronger signal. KITT talks *to* Michael; Michael
talks *to* KITT (which the transcriber writes as kit / kitt / kid). So:

  1. seed a KITT centroid from every line that says "Michael"
  2. seed a Michael centroid from every line that says "KITT" / "kit" / "kid"
  3. assign every utterance to the nearer centroid, recompute, repeat

An utterance is left unassigned when it is not close to either centroid, so
the narrator and the guest cast do not get swept in.

    python3 separate.py                  # split the whole corpus
    python3 separate.py --floor 0.25     # looser assignment
    python3 separate.py --seconds 45

Output: data/clips/kitt-only.wav and data/clips/michael-only.wav.
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

import numpy as np

import pick  # same directory: reuse loading, slicing, pitch and wav helpers

HOME = Path(os.environ.get("KITT_HOME", "/home/mark/kitt-voice"))
CLIPS = HOME / "data" / "clips"

MICHAEL_RE = re.compile(r"\bmichael\b", re.I)
KITT_RE = re.compile(r"\bkitt?\b|\bkids?\b", re.I)

KITT_WORDS = ["michael", "affirmative", "sensor", "scanner", "turbo",
              "compute", "i'm afraid", "my scanner", "negative", "my sensors"]
MICHAEL_WORDS = ["kitt", "kit", "kid", "buddy", "pal"]


def unit(a: np.ndarray) -> np.ndarray:
    return a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-9)


def word_rate(words: list[str], items: list[dict], minutes: float) -> float:
    text = " ".join(r["text"].lower() for r in items)
    return sum(text.count(w) for w in words) / max(minutes, 1e-9)


def report(name: str, items: list[dict], pitch_of) -> None:
    mins = sum(r["end"] - r["start"] for r in items) / 60
    eps = len({r["episode"] for r in items})
    pitch = pitch_of(items)
    print(f"\n--- {name} ------------------------------------------")
    print(f"    {len(items)} utterances, {mins:.1f} min, {eps} episodes, "
          f"KITT-words/min {word_rate(KITT_WORDS, items, mins):.1f}, "
          f"Michael-words/min {word_rate(MICHAEL_WORDS, items, mins):.1f}"
          + (f", median pitch {pitch:.0f} Hz" if pitch else ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--floor", type=float, default=0.20,
                    help="minimum cosine similarity to a centroid to be assigned")
    ap.add_argument("--iters", type=int, default=8)
    ap.add_argument("--seconds", type=float, default=45.0)
    ap.add_argument("--sample", type=int, default=14, help="lines to print per group")
    args = ap.parse_args(argv)

    rows = pick.load_rows()
    if not rows:
        print("no segmented utterances yet")
        return 1
    emb = unit(np.array([r["emb"] for r in rows], dtype=np.float32))

    kitt_seed = np.array([bool(MICHAEL_RE.search(r["text"])) for r in rows])
    mike_seed = np.array([bool(KITT_RE.search(r["text"])) for r in rows])
    # A line that names both is no use as a seed for either.
    both = kitt_seed & mike_seed
    kitt_seed &= ~both
    mike_seed &= ~both
    print(f"{len(rows)} utterances; seeds: KITT {kitt_seed.sum()}, "
          f"Michael {mike_seed.sum()}, both (dropped) {both.sum()}")

    ck = unit(emb[kitt_seed].mean(axis=0, keepdims=True))[0]
    cm = unit(emb[mike_seed].mean(axis=0, keepdims=True))[0]

    assign = np.full(len(rows), -1, dtype=int)   # -1 = unassigned
    for it in range(args.iters):
        sk, sm = emb @ ck, emb @ cm
        take_k = (sk >= sm) & (sk >= args.floor)
        take_m = (sm > sk) & (sm >= args.floor)
        new = np.where(take_k, 0, np.where(take_m, 1, -1))
        if it and np.array_equal(new, assign):
            print(f"converged after {it + 1} passes")
            break
        assign = new
        if take_k.any():
            ck = unit(emb[take_k].mean(axis=0, keepdims=True))[0]
        if take_m.any():
            cm = unit(emb[take_m].mean(axis=0, keepdims=True))[0]

    kitt = [r for r, a in zip(rows, assign) if a == 0]
    mike = [r for r, a in zip(rows, assign) if a == 1]
    other = int((assign == -1).sum())
    print(f"assigned: KITT {len(kitt)}, Michael {len(mike)}, left out {other}")

    def pitch_of(items: list[dict]) -> float:
        longest = sorted(items, key=lambda r: -(r["end"] - r["start"]))[:5]
        vals = [pick.median_f0(pick.read_slice(r["episode"], r["start"], r["end"]))
                for r in longest]
        vals = [v for v in vals if v]
        return float(np.median(vals)) if vals else 0.0

    report("KITT", kitt, pitch_of)
    report("Michael", mike, pitch_of)

    rng = np.random.default_rng(1)
    for name, items in (("KITT", kitt), ("Michael", mike)):
        print(f"\n  sample {name} lines:")
        for r in rng.choice(len(items), min(args.sample, len(items)), replace=False):
            print(f"    {items[r]['text'][:84]}")

    CLIPS.mkdir(parents=True, exist_ok=True)
    for name, items in (("kitt-only", kitt), ("michael-only", mike)):
        longest = sorted(items, key=lambda r: -(r["end"] - r["start"]))
        parts, acc = [], 0.0
        for r in longest:
            if acc >= args.seconds:
                break
            s = pick.read_slice(r["episode"], r["start"], r["end"])
            if s is None or len(s) == 0:
                continue
            parts.append(s)
            parts.append(np.zeros(int(0.35 * pick.SAMPLE_RATE), dtype=np.float32))
            acc += r["end"] - r["start"]
        if parts:
            out = CLIPS / f"{name}.wav"
            pick.write_wav(out, np.concatenate(parts))
            print(f"preview -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
