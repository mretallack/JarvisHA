#!/usr/bin/env python3
"""Transcribe the re-cut pieces.

`resplit.py` cuts each stored segment at speaker changes, so a piece is short
and single-speaker. Its text is unknown (the old transcript described the
whole segment), so it has to be transcribed again -- but only for the pieces,
which is a fraction of the audio.

    python3 asr_pieces.py --episode Popcornarchive-knightRiderS01E03DeadlyManeuvers
    python3 asr_pieces.py --all

Rewrites data/pieces/<episode>.jsonl with a "text" on every piece, and
checkpoints each episode so --all resumes.
"""

from __future__ import annotations

import argparse
import json
import time
import wave
from pathlib import Path

import numpy as np

import pipeline as pl

PIECES = pl.DATA / "pieces"


def transcribe(segments) -> str:
    asr = pl.get_asr()
    parts = [s.text.strip() for s in segments if s.text.strip()]
    return " ".join(parts)


def run_episode(ident: str, args) -> dict:
    src = PIECES / f"{ident}.jsonl"
    wav = pl.WAV16 / f"{ident}.wav"
    if not src.exists() or not wav.exists():
        return {"pieces": 0, "note": "missing pieces or wav"}

    rows = [json.loads(line) for line in src.open()]
    with wave.open(str(wav), "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

    asr = pl.get_asr()
    t0 = time.time()
    done = 0
    for r in rows:
        a = max(0, int(r["start"] * pl.SAMPLE_RATE))
        b = min(len(audio), int(r["end"] * pl.SAMPLE_RATE))
        if b - a < int(0.2 * pl.SAMPLE_RATE):
            r["text"] = r.get("text", "")
            continue
        segs, _info = asr.transcribe(audio[a:b], language="en", beam_size=1,
                                     vad_filter=False, condition_on_previous_text=False)
        r["text"] = transcribe(segs)
        done += 1
        if done % 50 == 0:
            print(f"  {ident}: {done}/{len(rows)} pieces, {time.time() - t0:.0f}s", flush=True)

    tmp = PIECES / f"{ident}.tmp"
    with tmp.open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    tmp.replace(src)
    return {"pieces": len(rows), "secs": round(time.time() - t0, 1)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    eps = [args.episode] if args.episode else sorted(p.stem for p in PIECES.glob("*.jsonl"))
    if args.limit:
        eps = eps[:args.limit]

    state = pl.load_state()
    n = 0
    for ident in eps:
        if args.all and state.get(ident, {}).get("stage") == "asr-pieces":
            continue
        info = run_episode(ident, args)
        pl.log(f"asr-pieces {ident}: {info}")
        if args.all:
            state.setdefault(ident, {})["stage"] = "asr-pieces"
            pl.save_state(state)
        print(f"{ident}: {info}")
        n += 1
    print(f"transcribed {n} episode(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
