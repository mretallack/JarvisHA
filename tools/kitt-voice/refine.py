#!/usr/bin/env python3
"""Split one voice group into the speakers inside it.

`pick.py` finds the group whose wording is most KITT-like, but a group can
still hold two speakers: KITT and Michael talk to each other constantly, and
their short lines embed similarly. This takes that group and runs a small
spherical k-means over its fingerprints, then reports each part so the pure
KITT part can be found and used for training.

    python3 refine.py                      # split pick.py's top group, k=2
    python3 refine.py --group 681 --k 3
    python3 refine.py --k 4 --seconds 40

Output: data/clips/split-k<k>-<i>.wav plus a printed summary. The part with
the highest KITT-word rate and the lowest Michael-word rate is the KITT voice.
"""

from __future__ import annotations

import argparse
import os
from collections import defaultdict
from pathlib import Path

import numpy as np

import pick  # same directory: reuse loading, slicing and pitch helpers

HOME = Path(os.environ.get("KITT_HOME", "/home/mark/kitt-voice"))
CLIPS = HOME / "data" / "clips"

# KITT talks TO Michael; Michael talks TO KITT. The transcriber renders "KITT"
# as kit / kitt / kid, which is exactly what we want to count here.
KITT_WORDS = ["michael", "affirmative", "sensor", "scanner", "turbo",
              "compute", "i'm afraid", "my scanner", "negative", "my sensors"]
MICHAEL_WORDS = ["kitt", "kit", "kid", "buddy", "pal"]


def kmeans(emb: np.ndarray, k: int, iters: int = 60, seed: int = 0) -> np.ndarray:
    """Spherical k-means on unit vectors. Deterministic: k-means++ style seeding
    from a fixed RNG, so the same corpus always gives the same split."""
    rng = np.random.default_rng(seed)
    n = len(emb)
    centers = [emb[rng.integers(n)]]
    for _ in range(k - 1):
        d = 1.0 - np.max(np.stack([emb @ c for c in centers]), axis=0)
        d = np.maximum(d, 0.0)
        p = d / d.sum() if d.sum() > 0 else np.full(n, 1.0 / n)
        centers.append(emb[rng.choice(n, p=p)])
    C = np.stack(centers)
    labels = np.zeros(n, dtype=int)
    for _ in range(iters):
        sim = emb @ C.T                      # (n, k) cosine similarity
        new = np.argmax(sim, axis=1)
        if np.array_equal(new, labels):
            break
        labels = new
        for j in range(k):
            m = labels == j
            if m.any():
                c = emb[m].mean(axis=0)
                C[j] = c / max(np.linalg.norm(c), 1e-9)
    return labels


def rate(words: list[str], items: list[dict], minutes: float) -> float:
    text = " ".join(r["text"].lower() for r in items)
    n = sum(text.count(w) for w in words)
    return n / max(minutes, 1e-9)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", type=int, default=0,
                    help="0 = take pick.py's top-ranked group; else an explicit label")
    ap.add_argument("--threshold", type=float, default=0.7,
                    help="the coarse clustering threshold used to pick the group")
    ap.add_argument("--k", type=int, default=2, help="how many speakers to split into")
    ap.add_argument("--seconds", type=float, default=40.0, help="max length of each preview")
    ap.add_argument("--min-utt", type=int, default=40)
    args = ap.parse_args(argv)

    rows = pick.load_rows()
    if not rows:
        print("no segmented utterances yet")
        return 1

    emb = np.array([r["emb"] for r in rows], dtype=np.float32)
    emb /= np.maximum(np.linalg.norm(emb, axis=1, keepdims=True), 1e-9)

    from scipy.cluster.hierarchy import fcluster, linkage
    z = linkage(emb, method="average", metric="cosine")
    labels = fcluster(z, t=args.threshold, criterion="distance")

    groups: dict[int, list[int]] = defaultdict(list)
    for i, lab in enumerate(labels):
        groups[int(lab)].append(i)

    def duration(idx: list[int]) -> float:
        return sum(rows[i]["end"] - rows[i]["start"] for i in idx)

    def score(idx: list[int]) -> float:
        if len(idx) < args.min_utt or duration(idx) < 3.0:
            return 0.0
        return rate(KITT_WORDS, [rows[i] for i in idx], duration(idx) / 60)

    if args.group:
        chosen = args.group
    else:
        chosen = max(groups, key=lambda g: (score(groups[g]), duration(groups[g])))
    idx = groups[chosen]
    print(f"group {chosen}: {len(idx)} utterances, {duration(idx) / 60:.1f} min, "
          f"KITT-words/min {score(idx):.1f}")

    sub = kmeans(emb[idx], args.k)
    parts: dict[int, list[int]] = defaultdict(list)
    for local, lab in enumerate(sub):
        parts[int(lab)].append(idx[local])

    CLIPS.mkdir(parents=True, exist_ok=True)
    ranked = sorted(parts.items(), key=lambda kv: -len(kv[1]))
    for rank, (lab, members) in enumerate(ranked):
        items = [rows[i] for i in members]
        mins = duration(members) / 60
        kitty = rate(KITT_WORDS, items, mins)
        mikey = rate(MICHAEL_WORDS, items, mins)
        eps = len({r["episode"] for r in items})
        longest = sorted(items, key=lambda r: -(r["end"] - r["start"]))
        pitch = [pick.median_f0(pick.read_slice(r["episode"], r["start"], r["end"]))
                 for r in longest[:3]]
        pitch = [p for p in pitch if p]
        print(f"\n--- part {rank} (k-means {lab}) -----------------------------")
        print(f"    {len(items)} utterances, {mins:.1f} min, {eps} episodes, "
              f"KITT-words/min {kitty:.1f}, Michael-words/min {mikey:.1f}"
              + (f", median pitch {np.median(pitch):.0f} Hz" if pitch else ""))
        for r in longest[:4]:
            print(f"      {r['episode'][-18:]} {r['start']:7.1f}  {r['text'][:74]}")

        parts_samples: list[np.ndarray] = []
        acc = 0.0
        for r in longest:
            if acc >= args.seconds:
                break
            s = pick.read_slice(r["episode"], r["start"], r["end"])
            if s is None or len(s) == 0:
                continue
            parts_samples.append(s)
            parts_samples.append(np.zeros(int(0.35 * pick.SAMPLE_RATE), dtype=np.float32))
            acc += r["end"] - r["start"]
        if parts_samples:
            out = CLIPS / f"split-k{args.k}-{rank}.wav"
            pick.write_wav(out, np.concatenate(parts_samples))
            print(f"    preview -> {out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
