#!/usr/bin/env python3
"""Pick the KITT voice out of the re-cut single-speaker pieces.

`resplit.py` cut every stored segment at speaker changes, so each piece holds
one speaker. That is what the earlier attempt could not get: a fingerprint over
a segment that carried KITT's line AND Michael's reply landed between the two
voices. Here every piece is one voice, so two centroids are enough.

The two voices are seeded from the script itself, not from a blind cluster:

  * KITT talks TO Michael   -> a line containing "michael" is KITT
  * Michael talks TO KITT   -> a line containing "kitt"/"kit"/"kid" is Michael

Then every piece is assigned to the nearer centroid, re-seeded a few times, and
only pieces with a clear margin to KITT are kept. Pieces are also required to
sit close to the final KITT centroid, which drops the strays a mixed segment
still leaves behind.

    python3 pick_pieces.py                 # report + preview-kitt.mp3
    python3 pick_pieces.py --seconds 90
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

import numpy as np

import pipeline as pl
import pick as pk

PIECES = pl.DATA / "pieces"
OUT = Path("/home/mark/kitt-voice/data")

KITT_WORDS = ["michael", "affirmative", "sensor", "scanner", "turbo",
              "compute", "i'm afraid", "my scanner", "negative", "my sensors"]
MICHAEL_WORDS = ["kitt", "kit", "kid", "buddy", "pal"]

KITT_RE = re.compile(r"\bmichael\b", re.I)
MICH_RE = re.compile(r"\bkitt?\b|\bkids?\b", re.I)


def load_pieces() -> list[dict]:
    rows, seen = [], set()
    for f in sorted(PIECES.glob("*.jsonl")):
        for line in f.open():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if not r.get("text", "").strip():
                continue
            key = (r["episode"], round(r["start"], 2), r["text"][:40])
            if key in seen:
                continue
            seen.add(key)
            rows.append(r)
    return rows


def unit(E: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(E, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return E / n


def centroid(E: np.ndarray, idx) -> np.ndarray:
    if len(idx) == 0:
        return None
    c = E[idx].mean(0)
    return c / (np.linalg.norm(c) or 1.0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=75.0, help="preview length")
    ap.add_argument("--iters", type=int, default=6)
    ap.add_argument("--margin", type=float, default=0.03,
                    help="min cosine margin over the other centroid")
    ap.add_argument("--min-sim", type=float, default=0.30,
                    help="min cosine to the final KITT centroid")
    args = ap.parse_args(argv)

    rows = load_pieces()
    if not rows:
        print("no pieces with text yet")
        return 1
    E = unit(np.array([r["emb"] for r in rows], dtype=np.float64))
    txt = [r["text"] for r in rows]
    dur = np.array([r["end"] - r["start"] for r in rows])

    kseed = np.array([bool(KITT_RE.search(t)) and not MICH_RE.search(t) for t in txt])
    mseed = np.array([bool(MICH_RE.search(t)) and not KITT_RE.search(t) for t in txt])
    print(f"pieces {len(rows)}  KITT seeds {kseed.sum()}  Michael seeds {mseed.sum()}")
    if kseed.sum() < 3 or mseed.sum() < 3:
        print("not enough seeds yet - transcription still running?")
        return 1

    ck, cm = centroid(E, np.where(kseed)[0]), centroid(E, np.where(mseed)[0])
    for it in range(args.iters):
        sk, sm = E @ ck, E @ cm
        to_k = sk > sm
        nk, nm = centroid(E, np.where(to_k)[0]), centroid(E, np.where(~to_k)[0])
        if nk is None or nm is None:
            break
        shift = np.linalg.norm(nk - ck) + np.linalg.norm(nm - cm)
        ck, cm = nk, nm
        if shift < 1e-6:
            break

    sk, sm = E @ ck, E @ cm
    is_k = sk > sm
    margin = sk - sm
    keep = is_k & (margin >= args.margin) & (sk >= args.min_sim)

    print(f"assigned KITT {int(is_k.sum())}  Michael {int((~is_k).sum())}")
    print(f"kept KITT {int(keep.sum())}  ({keep.sum()*dur[keep].mean()/60:.1f} min)")
    print(f"KITT centroid vs Michael centroid cosine: {float(ck @ cm):.3f}")

    # how clean is the split, judged by the script itself?
    kt = np.array([any(w in t.lower() for w in KITT_WORDS) for t in txt])
    mt = np.array([any(w in t.lower() for w in MICHAEL_WORDS) for t in txt])
    print(f"of kept pieces: {int((keep & kt).sum())} say a KITT word, "
          f"{int((keep & mt).sum())} say a Michael word")
    print(f"of dropped:     {int((~keep & kt).sum())} say a KITT word, "
          f"{int((~keep & mt).sum())} say a Michael word")

    # per-episode coverage
    from collections import Counter
    eps = Counter(r["episode"] for r, k in zip(rows, keep) if k)
    print(f"kept pieces span {len(eps)} episodes")

    # preview: spread across episodes, best margin first
    order = np.argsort(-margin)
    picked, total, per_ep = [], 0.0, Counter()
    for i in order:
        if not keep[i]:
            continue
        if per_ep[rows[i]["episode"]] >= 8:
            continue
        if total + dur[i] > args.seconds:
            continue
        picked.append(i)
        total += dur[i] + 0.12
        per_ep[rows[i]["episode"]] += 1
    picked.sort(key=lambda i: (rows[i]["episode"], rows[i]["start"]))

    gap = np.zeros(int(0.12 * pl.SAMPLE_RATE), dtype=np.float32)
    chunks = []
    for i in picked:
        r = rows[i]
        a = pk.read_slice(r["episode"], r["start"], r["end"])
        if a is None or len(a) == 0:
            continue
        chunks.append(a)
        chunks.append(gap)
    if not chunks:
        print("nothing to write")
        return 1
    audio = np.concatenate(chunks)
    wav = OUT / "preview-kitt.wav"
    pk.write_wav(wav, audio)
    mp3 = OUT / "preview-kitt.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav),
                    "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-codec:a", "libmp3lame", "-q:a", "4", str(mp3)], check=True)
    print(f"wrote {mp3}  {len(picked)} pieces  {total:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
