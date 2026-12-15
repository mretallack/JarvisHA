#!/usr/bin/env python3
"""Speaker diarization per episode, with sherpa-onnx.

The hand-rolled route (VAD segments + one fingerprint each + clustering) could
not tell KITT from Michael: a VAD segment often holds both voices, so its
fingerprint lands between them, and short noisy pieces did not cluster by
speaker either.

sherpa-onnx ships a proper diarization pipeline -- the pyannote segmentation
model plus the titanet speaker embedding -- and it runs on CPU. It returns
speaker-labelled time ranges, so a clip is single-speaker by construction.

    python3 diarize.py --episode Popcornarchive-knightRiderS01E03DeadlyManeuvers
    python3 diarize.py --all

Output: data/diar/<episode>.jsonl  ({start, end, speaker} per turn)
        data/state.json gets stage "diarized", so --all resumes.
"""

from __future__ import annotations

import argparse
import json
import time
import wave
from pathlib import Path

import numpy as np

import pipeline as pl

DIAR = pl.DATA / "diar"
SEG_MODEL = pl.MODELS / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx"


def read_wav16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == pl.SAMPLE_RATE, w.getframerate()
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def get_diar(threshold: float, threads: int):
    import sherpa_onnx

    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(SEG_MODEL)),
            num_threads=threads,
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(pl.EMB_MODEL), num_threads=threads),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=threshold),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    if not cfg.validate():
        raise SystemExit("bad diarization config")
    return sherpa_onnx.OfflineSpeakerDiarization(cfg)


def run_episode(ident: str, args) -> dict:
    wav = pl.WAV16 / f"{ident}.wav"
    if not wav.exists():
        return {"turns": 0, "note": "no wav"}
    samples = read_wav16(wav)
    sd = get_diar(args.threshold, args.threads)
    if sd.sample_rate != pl.SAMPLE_RATE:
        raise SystemExit(f"model wants {sd.sample_rate} Hz, wav is {pl.SAMPLE_RATE}")
    t0 = time.time()
    res = sd.process(samples).sort_by_start_time()
    turns = [{"start": round(float(r.start), 3), "end": round(float(r.end), 3),
              "speaker": int(r.speaker)} for r in res]
    out = DIAR / f"{ident}.jsonl"
    tmp = DIAR / f"{ident}.tmp"
    with tmp.open("w") as fh:
        for t in turns:
            fh.write(json.dumps(t) + "\n")
    tmp.replace(out)
    spk = sorted({t["speaker"] for t in turns})
    mins = sum(t["end"] - t["start"] for t in turns) / 60
    return {"turns": len(turns), "speakers": len(spk), "speech_min": round(mins, 1),
            "secs": round(time.time() - t0, 1)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--threshold", type=float, default=0.6)
    ap.add_argument("--threads", type=int, default=pl.THREADS)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    DIAR.mkdir(parents=True, exist_ok=True)
    eps = [args.episode] if args.episode else sorted(p.stem for p in pl.WAV16.glob("*.wav"))
    if args.limit:
        eps = eps[:args.limit]

    state = pl.load_state()
    n = 0
    for ident in eps:
        if args.all and state.get(ident, {}).get("diar"):
            continue
        info = run_episode(ident, args)
        pl.log(f"diarize {ident}: {info}")
        if args.all:
            state.setdefault(ident, {})["diar"] = True
            state[ident]["speakers"] = info.get("speakers", 0)
            pl.save_state(state)
        print(f"{ident}: {info}", flush=True)
        n += 1
    print(f"diarized {n} episode(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
