#!/usr/bin/env python3
"""Re-cut the VAD segments at speaker changes.

The first pass cut the audio with the voice-activity detector alone, so a
segment runs until the speaker pauses -- and in a two-hander like Knight Rider
that often means KITT's line and Michael's reply land in ONE segment. A
fingerprint taken over a mixed segment sits between the two voices, which is
why clustering the corpus produced a thousand fragments and why the group
Mark heard as "KITT" also carried Michael.

This walks each stored segment with a sliding window, fingerprints every
window, and cuts where the fingerprint jumps. The result is short,
single-speaker pieces -- which is also exactly the shape a VITS voice wants.

    python3 resplit.py --episode Popcornarchive-knightRiderS01E03DeadlyManeuvers
    python3 resplit.py --all

Output: data/pieces/<episode>.jsonl  ({episode, start, end, emb} per piece)
        data/state.json gets a "pieces" stage per episode, so --all resumes.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

import pipeline as pl

PIECES = pl.DATA / "pieces"


def unit(v: np.ndarray) -> np.ndarray:
    return v / max(float(np.linalg.norm(v)), 1e-9)


def cut_segment(samples: np.ndarray, window: int, hop: int,
                split_sim: float, min_piece: int) -> list[tuple[int, int, np.ndarray]]:
    """Return [(start_frame, end_frame, unit_embedding)] for one segment."""
    n = len(samples)
    if n < 2 * window:
        e = pl.embed(samples)
        if not e:
            return []
        return [(0, n, unit(np.array(e, dtype=np.float32)))]

    starts = list(range(0, n - window + 1, hop))
    embs, keep = [], []
    for s in starts:
        e = pl.embed(samples[s:s + window])
        if not e:
            continue
        keep.append(s)
        embs.append(np.array(e, dtype=np.float32))
    if not embs:
        return []
    E = np.stack(embs)
    E /= np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-9)

    # Cut where two neighbouring windows stop looking like the same voice.
    cuts = [0]
    for i in range(1, len(E)):
        if float(E[i - 1] @ E[i]) < split_sim:
            cuts.append(i)
    cuts.append(len(E))

    pieces: list[tuple[int, int, np.ndarray]] = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        lo = keep[a]
        hi = keep[b - 1] + window
        pieces.append((lo, min(hi, n), unit(E[a:b].mean(axis=0))))

    # Glue anything too short into its longer neighbour: a 0.4 s scrap is not
    # a usable training clip and its fingerprint is noise.
    merged: list[tuple[int, int, np.ndarray]] = []
    for p in pieces:
        if merged and (p[1] - p[0]) < min_piece:
            prev = merged[-1]
            if (prev[1] - prev[0]) >= (p[1] - p[0]):
                continue
            merged.pop()
        merged.append(p)
    return merged


def run_episode(ident: str, args) -> dict:
    wav = pl.WAV16 / f"{ident}.wav"
    seg_file = pl.SEGS / f"{ident}.jsonl"
    if not wav.exists() or not seg_file.exists():
        return {"pieces": 0, "segments": 0, "note": "missing wav or segments"}

    with __import__("wave").open(str(wav), "rb") as w:
        n = w.getnframes()
        audio = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0

    segs = [json.loads(line) for line in seg_file.open()]
    out = []
    t0 = time.time()
    for k, seg in enumerate(segs):
        a = max(0, int(seg["start"] * pl.SAMPLE_RATE))
        b = min(len(audio), int(seg["end"] * pl.SAMPLE_RATE))
        if b - a < int(0.3 * pl.SAMPLE_RATE):
            continue
        for lo, hi, emb in cut_segment(audio[a:b], args.window, args.hop,
                                       args.split_sim, args.min_piece):
            out.append({"episode": ident,
                        "start": round((a + lo) / pl.SAMPLE_RATE, 3),
                        "end": round((a + hi) / pl.SAMPLE_RATE, 3),
                        "text": seg.get("text", "") if (lo == 0 and hi == b - a) else "",
                        "emb": [round(float(x), 5) for x in emb]})
        if (k + 1) % 50 == 0:
            print(f"  {ident}: {k + 1}/{len(segs)} segments, {len(out)} pieces, "
                  f"{time.time() - t0:.0f}s", flush=True)

    PIECES.mkdir(parents=True, exist_ok=True)
    tmp = PIECES / f"{ident}.tmp"
    with tmp.open("w") as fh:
        for r in out:
            fh.write(json.dumps(r) + "\n")
    tmp.replace(PIECES / f"{ident}.jsonl")
    d = np.array([r["end"] - r["start"] for r in out]) if out else np.zeros(1)
    return {"pieces": len(out), "segments": len(segs),
            "median_s": float(np.median(d)), "secs": round(time.time() - t0, 1)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", help="one episode id")
    ap.add_argument("--all", action="store_true", help="every episode, resumable")
    ap.add_argument("--window", type=int, default=int(1.5 * pl.SAMPLE_RATE))
    ap.add_argument("--hop", type=int, default=int(0.5 * pl.SAMPLE_RATE))
    ap.add_argument("--split-sim", type=float, default=0.45,
                    help="cut where two neighbouring windows are less alike than this")
    ap.add_argument("--min-piece", type=int, default=int(1.2 * pl.SAMPLE_RATE))
    ap.add_argument("--limit", type=int, default=0, help="stop after N episodes")
    args = ap.parse_args(argv)

    eps = [args.episode] if args.episode else sorted(
        p.stem for p in pl.SEGS.glob("*.jsonl"))
    if args.limit:
        eps = eps[:args.limit]

    state = pl.load_state()
    done = 0
    for ident in eps:
        if args.all and state.get(ident, {}).get("stage") in ("resplit", "asr-pieces"):
            continue
        info = run_episode(ident, args)
        pl.log(f"resplit {ident}: {info}")
        state.setdefault(ident, {})["pieces"] = info.get("pieces", 0)
        if args.all:
            state[ident]["stage"] = "resplit"
        pl.save_state(state)
        done += 1
        print(f"{ident}: {info}")
    print(f"resplit {done} episode(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
