#!/usr/bin/env python3
"""Sweep the speaker-clustering threshold without re-segmenting.

`sherpa-onnx` returns diarization as speaker-labelled turns, and its clustering
threshold decides how many speakers come out. Re-running the whole pipeline per
threshold costs ~26 minutes an episode, so this takes the turn boundaries the
pipeline already found, fingerprints each turn once, and then clusters that
small set of vectors at as many thresholds as we like.

    python3 cluster_turns.py --episode <id> --thresholds 0.2,0.3,0.4,0.5,0.6

Prints, per threshold: number of clusters, and for each cluster its minutes,
how often it says "Michael" (KITT's tell) and how often it says "KITT".
"""

from __future__ import annotations

import argparse
import json
import re
import wave
from collections import defaultdict
from pathlib import Path

import numpy as np

import pipeline as pl

DIAR = pl.DATA / "diar"
KITT_RE = re.compile(r"\bmichael\b", re.I)
MICH_RE = re.compile(r"\bkitt\b|\bkit\b", re.I)


def read_wav16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def load_jsonl(p: Path) -> list[dict]:
    return [json.loads(l) for l in p.open() if l.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", required=True)
    ap.add_argument("--thresholds", default="0.2,0.3,0.4,0.5,0.6")
    ap.add_argument("--model", default=None, help="embedding onnx (default: pipeline's)")
    ap.add_argument("--min-chunk", type=float, default=1.5,
                    help="merge neighbouring turns until a chunk is this many seconds")
    args = ap.parse_args(argv)

    if args.model:
        import sherpa_onnx
        _ex = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=args.model, num_threads=pl.THREADS))

        def _embed(samples):
            st = _ex.create_stream()
            st.accept_waveform(pl.SAMPLE_RATE, samples)
            st.input_finished()
            if not _ex.is_ready(st):
                return []
            return [round(float(x), 5) for x in _ex.compute(st)]
        pl.embed = _embed
        print(f"embedding model: {args.model}")

    ident = args.episode
    turns = load_jsonl(DIAR / f"{ident}.jsonl")
    segs = load_jsonl(pl.SEGS / f"{ident}.jsonl")
    audio = read_wav16(pl.WAV16 / f"{ident}.wav")

    # text per turn (same mapping label_kitt uses)
    segs = sorted(segs, key=lambda s: s["start"])
    for t in turns:
        best, best_ov = "", 0.0
        for s in segs:
            if s["end"] <= t["start"]:
                continue
            if s["start"] >= t["end"]:
                break
            ov = min(t["end"], s["end"]) - max(t["start"], s["start"])
            if ov > best_ov:
                best_ov, best = ov, s.get("text", "")
        t["text"] = best.strip()

    print(f"{ident}: {len(turns)} turns, merging to >= {args.min_chunk}s chunks...", flush=True)
    chunks: list[dict] = []
    for t in sorted(turns, key=lambda x: x["start"]):
        if chunks and t["start"] - chunks[-1]["end"] <= 0.6 \
                and (chunks[-1]["end"] - chunks[-1]["start"]) < args.min_chunk:
            c = chunks[-1]
            c["end"] = t["end"]
            if t.get("text"):
                c["text"] = (c["text"] + " " + t["text"]).strip()
        else:
            chunks.append(dict(t))
    turns = [c for c in chunks if c["end"] - c["start"] >= 0.6]
    print(f"  -> {len(turns)} chunks", flush=True)

    E = []
    for t in turns:
        a = max(0, int(t["start"] * pl.SAMPLE_RATE))
        b = min(len(audio), int(t["end"] * pl.SAMPLE_RATE))
        v = pl.embed(audio[a:b]) if b - a >= int(0.3 * pl.SAMPLE_RATE) else []
        E.append(v if v else [0.0] * 192)
    E = np.array(E, dtype=np.float64)
    n = np.linalg.norm(E, axis=1, keepdims=True)
    n[n == 0] = 1
    E = E / n

    S = E @ E.T
    dur = np.array([t["end"] - t["start"] for t in turns])

    from scipy.cluster.hierarchy import linkage, fcluster
    from scipy.spatial.distance import squareform
    D = 1.0 - S
    np.fill_diagonal(D, 0.0)
    D = (D + D.T) / 2.0
    np.clip(D, 0.0, 2.0, out=D)
    Z = linkage(squareform(D, checks=False), method="average")

    for th in [float(x) for x in args.thresholds.split(",")]:
        lab = fcluster(Z, t=th, criterion="distance")
        groups = defaultdict(list)
        for i, l in enumerate(lab):
            groups[l].append(i)
        big = {k: v for k, v in groups.items() if dur[v].sum() >= 60}
        print(f"\n=== cosine distance {th} (sim {1-th:.2f}): {len(groups)} clusters, "
              f"{len(big)} with >=1 min ===")
        for k, v in sorted(big.items(), key=lambda kv: -dur[kv[1]].sum())[:12]:
            mins = dur[v].sum() / 60
            txts = [turns[i]["text"] for i in v]
            mn = sum(len(KITT_RE.findall(x.lower())) for x in txts)
            kn = sum(len(MICH_RE.findall(x.lower())) for x in txts)
            print(f"   c{k:>4}  {mins:6.1f} min  {len(v):>4} chunks  Michael {mn:>3}  KITT {kn:>3}   "
                  f"e.g. {txts[0][:60]!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
