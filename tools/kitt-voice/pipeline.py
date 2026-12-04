#!/usr/bin/env python3
"""KITT voice pipeline - stage 1: fetch episodes, split speech, label speakers.

Runs entirely on CPU. Every step is resumable: the job can be killed at any
point and restarted, because progress is written to data/state.json and the
segment file is appended to block by block.

How it works
------------
1. fetch    download the episode from archive.org (resumable), extract 16 kHz
            mono wav, delete the video.
2. segment  walk the wav in 12-minute blocks. Per block: VAD -> speaker
            diarization -> ASR. Each block is appended to
            data/segments/<id>.jsonl and checkpointed.

A 12-minute block takes roughly 15 minutes of CPU on this box, so one block
comfortably fits inside a single cron wake.

Environment
-----------
  KITT_HOME   project data root (default: /home/mark/kitt-voice)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

HOME = Path(os.environ.get("KITT_HOME", "/home/mark/kitt-voice"))
MODELS = HOME / "models"
DATA = HOME / "data"
RAW = DATA / "raw"
WAV16 = DATA / "wav16"
SEGS = DATA / "segments"
STATE = DATA / "state.json"
EPISODES = DATA / "episodes.json"

ARCHIVE_ID_PREFIX = "Popcornarchive-knightRider"
ARCHIVE_SEARCH = (
    "https://archive.org/advancedsearch.php?q=identifier%3A"
    f"{ARCHIVE_ID_PREFIX}*&fl%5B%5D=identifier&fl%5B%5D=title&rows=200&output=json"
)
DOWNLOAD = "https://archive.org/download/{id}/{id}.mp4"

SAMPLE_RATE = 16000
BLOCK_SECONDS = 1200
FFMPEG = "ffmpeg"
THREADS = min(4, os.cpu_count() or 1)

SEG_MODEL = MODELS / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx"
EMB_MODEL = MODELS / "nemo_en_titanet_small.onnx"
VAD_MODEL = MODELS / "silero_vad.onnx"


# ---------------------------------------------------------------- state / log

def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(STATE)


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    logfile = HOME / "logs" / "pipeline.log"
    logfile.parent.mkdir(parents=True, exist_ok=True)
    with logfile.open("a") as fh:
        fh.write(line + "\n")


# ---------------------------------------------------------------- models

_embedder = None
_asr = None


def get_embedder():
    """Speaker embedding extractor: one 192-number fingerprint per utterance.

    Why not full diarization: pyannote segmentation runs at about half real
    time and dominated the cost (~7 minutes per 12-minute block). A fingerprint
    per utterance plus one clustering pass at the end gives the same answer --
    which voice is KITT -- for a fraction of the CPU.
    """
    global _embedder
    if _embedder is None:
        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(EMB_MODEL), num_threads=THREADS)
        _embedder = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    return _embedder


def embed(samples) -> list[float]:
    ex = get_embedder()
    stream = ex.create_stream()
    stream.accept_waveform(SAMPLE_RATE, samples)
    stream.input_finished()
    if not ex.is_ready(stream):
        return []
    v = ex.compute(stream)
    return [round(float(x), 5) for x in v]


def get_asr():
    global _asr
    if _asr is None:
        from faster_whisper import WhisperModel

        _asr = WhisperModel(str(MODELS), device="cpu", compute_type="int8", cpu_threads=4)
    return _asr


def vad_segments(samples: np.ndarray) -> list[dict]:
    import sherpa_onnx

    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(VAD_MODEL)
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = 0.25
    cfg.silero_vad.min_speech_duration = 0.25
    cfg.silero_vad.max_speech_duration = 8.0
    cfg.sample_rate = SAMPLE_RATE
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)

    out: list[dict] = []
    window = 512
    for i in range(0, len(samples), window):
        vad.accept_waveform(samples[i:i + window])
        while not vad.empty():
            s = vad.front
            out.append({"start": s.start / SAMPLE_RATE,
                        "end": (s.start + len(s.samples)) / SAMPLE_RATE})
            vad.pop()
    vad.flush()
    while not vad.empty():
        s = vad.front
        out.append({"start": s.start / SAMPLE_RATE,
                    "end": (s.start + len(s.samples)) / SAMPLE_RATE})
        vad.pop()
    return out


# ---------------------------------------------------------------- wav helpers

def wav_info(path: Path) -> tuple[int, int]:
    """(frames, sample_rate) without reading the audio."""
    with wave.open(str(path), "rb") as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1, "expect 16-bit mono"
        return w.getnframes(), w.getframerate()


def read_block(path: Path, offset_frames: int, frames: int) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SAMPLE_RATE
        w.setpos(offset_frames)
        data = np.frombuffer(w.readframes(frames), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


# ---------------------------------------------------------------- steps

def cmd_list(_args) -> int:
    import urllib.request

    with urllib.request.urlopen(ARCHIVE_SEARCH, timeout=60) as resp:
        payload = json.load(resp)
    out = []
    for d in payload["response"]["docs"]:
        ident = d["identifier"]
        out.append({"id": ident,
                    "episode": ident.replace(ARCHIVE_ID_PREFIX, ""),
                    "title": d.get("title", "")})
    out.sort(key=lambda x: x["episode"])
    EPISODES.write_text(json.dumps(out, indent=1))
    log(f"listed {len(out)} episodes")
    return 0


def cmd_fetch(args) -> int:
    ident = args.episode_id
    wav = WAV16 / f"{ident}.wav"
    if wav.exists() and wav.stat().st_size > 1_000_000:
        log(f"{ident}: wav present, skip fetch")
        return 0

    RAW.mkdir(parents=True, exist_ok=True)
    WAV16.mkdir(parents=True, exist_ok=True)
    mp4 = RAW / f"{ident}.mp4"
    url = DOWNLOAD.format(id=ident)

    t0 = time.time()
    # -C - resumes a partial download, so a killed chunk is not wasted work.
    subprocess.run(["curl", "-sL", "--retry", "3", "--retry-delay", "5",
                    "-C", "-", "-o", str(mp4), url], check=True)
    log(f"{ident}: downloaded {mp4.stat().st_size / 1e6:.0f} MB in {time.time() - t0:.0f}s")

    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(mp4), "-vn",
                    "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(wav)],
                   check=True)
    mp4.unlink(missing_ok=True)
    frames, _ = wav_info(wav)
    blocks = (frames + BLOCK_SECONDS * SAMPLE_RATE - 1) // (BLOCK_SECONDS * SAMPLE_RATE)
    state = load_state()
    state[ident] = {"stage": "fetched", "blocks": blocks, "blocks_done": 0,
                    "minutes": round(frames / SAMPLE_RATE / 60, 1)}
    save_state(state)
    log(f"{ident}: wav {wav.stat().st_size / 1e6:.0f} MB, {blocks} blocks")
    return 0


def merge_regions(regions: list[dict], max_len: float = 20.0, max_gap: float = 0.5) -> list[dict]:
    """Glue neighbouring speech regions into utterances of at most max_len seconds."""
    merged: list[dict] = []
    for r in regions:
        if (merged and r["start"] - merged[-1]["end"] < max_gap
                and r["end"] - merged[-1]["start"] <= max_len):
            merged[-1]["end"] = r["end"]
        else:
            merged.append(dict(r))
    return merged


def process_block(ident: str, block: int, total_blocks: int) -> int:
    wav = WAV16 / f"{ident}.wav"
    out = SEGS / f"{ident}.jsonl"
    SEGS.mkdir(parents=True, exist_ok=True)

    offset_frames = block * BLOCK_SECONDS * SAMPLE_RATE
    samples = read_block(wav, offset_frames, BLOCK_SECONDS * SAMPLE_RATE)
    offset = offset_frames / SAMPLE_RATE
    dur = len(samples) / SAMPLE_RATE

    t0 = time.time()
    regions = vad_segments(samples)
    t1 = time.time()

    utterances = merge_regions(regions)
    asr = get_asr()
    kept = 0
    with out.open("a") as fh:
        for u in utterances:
            if u["end"] - u["start"] < 0.35:
                continue
            chunk = samples[int(u["start"] * SAMPLE_RATE):int(u["end"] * SAMPLE_RATE)]
            if len(chunk) < SAMPLE_RATE // 4:
                continue
            segs, _ = asr.transcribe(chunk, language="en", beam_size=1,
                                     condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segs).strip()
            if not text:
                continue
            u["emb"] = embed(chunk)
            fh.write(json.dumps({
                "episode": ident,
                "block": block,
                "start": round(offset + u["start"], 3),
                "end": round(offset + u["end"], 3),
                "text": text,
                "rms": round(float(np.sqrt(np.mean(chunk ** 2))), 5),
                "emb": u["emb"],
            }) + "\n")
            kept += 1
    t2 = time.time()
    log(f"{ident}: block {block + 1}/{total_blocks} -> {kept} utterances  "
        f"vad {t1 - t0:.0f}s total {t2 - t0:.0f}s  (audio {dur / 60:.1f} min)")

    state = load_state()
    entry = state.get(ident, {})
    entry.update({"stage": "fetched", "blocks": total_blocks, "blocks_done": block + 1})
    state[ident] = entry
    save_state(state)
    return kept


def finish_episode(ident: str) -> None:
    state = load_state()
    entry = state.get(ident, {})
    entry["stage"] = "segmented"
    entry["done"] = time.strftime("%Y-%m-%d %H:%M:%S")
    state[ident] = entry
    save_state(state)
    log(f"{ident}: DONE")


def cmd_segment(args) -> int:
    ident = args.episode_id
    wav = WAV16 / f"{ident}.wav"
    if not wav.exists():
        log(f"{ident}: no wav, run fetch first")
        return 1
    frames, _ = wav_info(wav)
    total = (frames + BLOCK_SECONDS * SAMPLE_RATE - 1) // (BLOCK_SECONDS * SAMPLE_RATE)
    done = load_state().get(ident, {}).get("blocks_done", 0)
    for block in range(done, total):
        process_block(ident, block, total)
    finish_episode(ident)
    return 0


def cmd_run(args) -> int:
    episodes = json.loads(EPISODES.read_text())
    deadline = time.time() + args.budget
    processed = 0
    blocks_this_run = 0

    for ep in episodes:
        ident = ep["id"]
        state = load_state()
        if state.get(ident, {}).get("stage") == "segmented":
            continue

        wav = WAV16 / f"{ident}.wav"
        if not wav.exists():
            if time.time() > deadline:
                log("budget reached before fetch, stopping")
                break
            try:
                cmd_fetch(argparse.Namespace(episode_id=ident))
            except Exception as exc:
                log(f"{ident}: fetch FAILED {exc!r}")
                state[ident] = {"stage": "error", "error": f"fetch: {exc!r}"}
                save_state(state)
                continue

        frames, _ = wav_info(wav)
        total = (frames + BLOCK_SECONDS * SAMPLE_RATE - 1) // (BLOCK_SECONDS * SAMPLE_RATE)
        done = load_state().get(ident, {}).get("blocks_done", 0)
        while done < total:
            if time.time() > deadline:
                log(f"budget reached mid-episode, stopping (block {done}/{total})")
                return 0
            if args.max_blocks and blocks_this_run >= args.max_blocks:
                log(f"block limit reached ({args.max_blocks}), stopping (block {done}/{total})")
                return 0
            try:
                process_block(ident, done, total)
                blocks_this_run += 1
            except Exception as exc:
                log(f"{ident}: block {done} FAILED {exc!r}")
                state = load_state()
                state[ident] = {"stage": "error", "error": f"block {done}: {exc!r}"}
                save_state(state)
                break
            done += 1
        else:
            finish_episode(ident)
            processed += 1

    log(f"run finished, {processed} episode(s) completed")
    return 0


def cmd_status(_args) -> int:
    episodes = json.loads(EPISODES.read_text()) if EPISODES.exists() else []
    state = load_state()
    done = [i for i, v in state.items() if v.get("stage") == "segmented"]
    err = [i for i, v in state.items() if v.get("stage") == "error"]
    partial = [i for i, v in state.items()
               if v.get("stage") == "fetched" and v.get("blocks_done")]
    utterances = sum(sum(1 for _ in f.open()) for f in SEGS.glob("*.jsonl"))
    print(f"episodes listed : {len(episodes)}")
    print(f"segmented       : {len(done)}")
    print(f"in progress     : {len(partial)}")
    print(f"failed          : {len(err)}")
    print(f"utterances      : {utterances}")
    print(f"blocks done     : {sum(v.get('blocks_done', 0) for v in state.values())}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="KITT voice corpus pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(func=cmd_list)
    f = sub.add_parser("fetch"); f.add_argument("episode_id"); f.set_defaults(func=cmd_fetch)
    s = sub.add_parser("segment"); s.add_argument("episode_id"); s.set_defaults(func=cmd_segment)
    r = sub.add_parser("run"); r.add_argument("--budget", type=int, default=1200)
    r.add_argument("--max-blocks", type=int, default=0, help="stop after N blocks (0 = budget only)")
    r.set_defaults(func=cmd_run)
    sub.add_parser("status").set_defaults(func=cmd_status)
    args = p.parse_args(argv)
    for d in (DATA, RAW, WAV16, SEGS, HOME / "logs"):
        d.mkdir(parents=True, exist_ok=True)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
