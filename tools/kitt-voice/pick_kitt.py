#!/usr/bin/env python3
"""Pick KITT out of each episode with a two-way, text-seeded split.

Why two voices and not many: within one episode the only split that matters is
KITT against everyone else. Seeding the two centroids from the script itself
makes that split reliable -- KITT says "Michael", Michael says "KITT" -- and a
per-episode split avoids the channel differences that wrecked a corpus-wide
clustering.

Segments the two voices share are dropped by the margin test, so what comes out
is the lines that clearly belong to one voice.

    python3 pick_kitt.py --episode <id>       # one episode
    python3 pick_kitt.py --all                # every segmented episode
    python3 pick_kitt.py --report             # how the last run went

Output: data/kitt/<episode>.jsonl  ({start, end, text, margin})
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

KITT = pl.DATA / "kitt"
CACHE = pl.DATA / "emb-cache"
MODEL = pl.MODELS / "nemo_en_titanet_large.onnx"

KITT_RE = re.compile(r"\bmichael\b", re.I)
MICH_RE = re.compile(r"\bkitt\b|\bkit\b", re.I)

_ex = None


def embedder():
    global _ex
    if _ex is None:
        import sherpa_onnx
        _ex = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(MODEL), num_threads=pl.THREADS))
    return _ex


def read_wav16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def embeddings(ident: str, segs: list[dict]) -> np.ndarray:
    CACHE.mkdir(parents=True, exist_ok=True)
    cf = CACHE / f"{ident}.npz"
    if cf.exists():
        z = np.load(cf)
        if len(z["start"]) == len(segs) and np.allclose(z["start"], [s["start"] for s in segs]):
            return z["emb"]
    audio = read_wav16(pl.WAV16 / f"{ident}.wav")
    ex = embedder()
    out = []
    for s in segs:
        a = max(0, int(s["start"] * pl.SAMPLE_RATE))
        b = min(len(audio), int(s["end"] * pl.SAMPLE_RATE))
        if b - a < int(0.5 * pl.SAMPLE_RATE):
            out.append(np.zeros(192))
            continue
        st = ex.create_stream()
        st.accept_waveform(pl.SAMPLE_RATE, audio[a:b])
        st.input_finished()
        out.append(np.array(ex.compute(st), dtype=np.float64) if ex.is_ready(st) else np.zeros(192))
    E = np.array(out)
    np.savez(cf, start=np.array([s["start"] for s in segs]), emb=E)
    return E


def unit(E: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(E, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return E / n


def centroid(E, idx):
    if len(idx) == 0:
        return None
    c = E[idx].mean(0)
    return c / (np.linalg.norm(c) or 1.0)


def run_episode(ident: str, margin: float, iters: int) -> dict | None:
    segs = [json.loads(l) for l in (pl.SEGS / f"{ident}.jsonl").open() if l.strip()]
    segs = [s for s in segs if (s["end"] - s["start"]) >= 1.0 and s.get("text", "").strip()]
    if len(segs) < 10:
        return None
    E = unit(embeddings(ident, segs))
    txt = [s["text"] for s in segs]

    k = np.array([bool(KITT_RE.search(t)) and not MICH_RE.search(t) for t in txt])
    m = np.array([bool(MICH_RE.search(t)) and not KITT_RE.search(t) for t in txt])
    if k.sum() < 2 or m.sum() < 2:
        return None
    ck, cm = centroid(E, np.where(k)[0]), centroid(E, np.where(m)[0])
    for _ in range(iters):
        to_k = (E @ ck) > (E @ cm)
        nk, nm = centroid(E, np.where(to_k)[0]), centroid(E, np.where(~to_k)[0])
        if nk is None or nm is None:
            break
        ck, cm = nk, nm

    sk, sm = E @ ck, E @ cm
    marg = sk - sm
    keep = [i for i in range(len(segs)) if marg[i] >= margin]
    KITT.mkdir(parents=True, exist_ok=True)
    with (KITT / f"{ident}.jsonl").open("w") as fh:
        for i in keep:
            s = segs[i]
            fh.write(json.dumps({"start": round(s["start"], 3), "end": round(s["end"], 3),
                                 "text": s["text"], "margin": round(float(marg[i]), 3)}) + "\n")
    mins = sum(segs[i]["end"] - segs[i]["start"] for i in keep) / 60
    return {"episode": ident, "kept": len(keep), "of": len(segs), "min": round(mins, 1),
            "centroid_cos": round(float(ck @ cm), 3),
            "kitt_words_kept": sum(txt[i].lower().count("michael") for i in keep),
            "mich_words_kept": sum(len(MICH_RE.findall(txt[i].lower())) for i in keep)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--margin", type=float, default=0.05)
    ap.add_argument("--iters", type=int, default=6)
    args = ap.parse_args(argv)

    if args.report:
        rows = [json.loads(l) for l in (KITT / "_report.jsonl").open()] if (KITT / "_report.jsonl").exists() else []
        tot = sum(r["min"] for r in rows)
        print(f"{len(rows)} episodes, {tot:.0f} min KITT audio")
        for r in sorted(rows, key=lambda r: -r["min"]):
            print(f"  {r['episode'][-28:]:>30}  {r['min']:6.1f} min  kept {r['kept']}/{r['of']}  "
                  f"centroid {r['centroid_cos']}  Michael-words {r['kitt_words_kept']}")
        return 0

    eps = [args.episode] if args.episode else sorted(p.stem for p in pl.SEGS.glob("*.jsonl"))
    KITT.mkdir(parents=True, exist_ok=True)
    rep = []
    for ident in eps:
        r = run_episode(ident, args.margin, args.iters)
        if r is None:
            print(f"{ident}: skipped")
            continue
        rep.append(r)
        print(f"{ident}: kept {r['kept']}/{r['of']} ({r['min']} min), "
              f"centroid cos {r['centroid_cos']}", flush=True)
        if args.all:
            with (KITT / "_report.jsonl").open("a") as fh:
                fh.write(json.dumps(r) + "\n")
    if rep:
        print(f"total {sum(r['min'] for r in rep):.1f} min KITT audio over {len(rep)} episodes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
