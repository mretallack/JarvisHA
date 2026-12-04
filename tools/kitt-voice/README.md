# KITT voice for JarvisHA

Build an on-device voice for JarvisHA that sounds like KITT (Knight Rider), and
wire it into the app.

Owner: Mark. Started 2026-12-04.

## Why this shape

JarvisHA is offline-first and runs its speech on the phone. The voice that fits
is a **Piper / VITS** model — the app already plans a Piper engine
(`app/src/main/kotlin/uk/org/retallack/jarvis/voice/tts/SherpaOnnxTtsEngine.kt`,
`ModelManager.kt`), and Piper runs on a phone CPU with no network.

The Coqui **XTTS streaming server** Mark linked
(<https://github.com/coqui-ai/xtts-streaming-server>) is a demo server: Docker,
an Nvidia GPU, one request at a time, code last touched 2024-06, model licence
CPML (non-commercial). It could clone a voice from a short sample, but it cannot
run on the phone and it cannot run on this box. Kept as a fallback only.

## Hardware reality (measured 2026-12-04)

| Item | Value | Consequence |
|---|---|---|
| CPU | Intel Celeron J4125, 4 cores | everything is CPU-bound and slow |
| AVX | none (SSE3/SSSE3 only) | many prebuilt ML wheels will not run |
| GPU | Intel UHD Graphics 600 (Gen9, i915) | **inference only** via OpenVINO; no training; and the device node is not readable by our user |
| RAM | 7.8 GB (≈4 GB free) | one 12-minute block at a time |

So: **no training on this machine.** Fine-tuning the voice needs a GPU — either a
rented one (a few £) or free cloud GPU hours. Mark has said weeks of CPU time is
acceptable for the corpus work, so the corpus is being built here and training is
a separate decision.

## Pipeline

```
archive.org episodes
      |  fetch.py stage (curl -C -, ffmpeg)        ~14 min / episode
      v
16 kHz mono wav
      |  VAD (silero)                              ~1 s / 12 min block
      |  speaker diarization (pyannote seg + titanet embeddings, onnx)
      |  ASR (faster-whisper tiny.en, int8)        ~1.5 min / 12 min block
      v
data/segments/<episode>.jsonl   one row per utterance: start, end, speaker, text
      |
      |  pick the KITT cluster  (TODO)
      v
data/clips/*.wav + metadata.csv  ->  training set
      |
      |  fine-tune VITS/Piper   (TODO - needs a GPU)
      v
kitt.onnx  ->  JarvisHA
```

Measured on this box: diarization runs at ~RTF 1.1, ASR at ~RTF 0.17. One
12-minute block costs about 15 minutes of CPU.

## Layout

| Path | What |
|---|---|
| `/home/mark/git/JarvisHA/tools/kitt-voice/pipeline.py` | the corpus pipeline (this directory is version-controlled) |
| `/home/mark/kitt-voice/` | data root: models, wavs, segments, logs (NOT in git) |
| `/home/mark/kitt-voice/logs/pipeline.log` | running log of every stage |
| `/home/mark/git/JarvisHA/tools/kitt-voice/run_corpus.sh` | loop that grinds the whole corpus; start it from a terminal |

## Commands

```bash
python3 /home/mark/git/JarvisHA/tools/kitt-voice/pipeline.py list
python3 /home/mark/git/JarvisHA/tools/kitt-voice/pipeline.py status
python3 /home/mark/git/JarvisHA/tools/kitt-voice/pipeline.py run --budget 1500
```

## Source and licence

Audio comes from the Internet Archive collection `Popcornarchive-knightRider*`
(41 episodes, seasons 1-2, ~33 hours). Knight Rider is Universal's copyright.
This is a personal, non-published experiment: **the trained voice stays on
Mark's phone and is never published or distributed.**

## Remaining work

1. Corpus: fetch + segment episodes (running under cron).
2. Pick the KITT speaker cluster and cut clean clips.
3. Denoise, normalise, and build `metadata.csv` (text per clip).
4. Fine-tune a VITS/Piper voice on a GPU (rented or free cloud hours).
5. Install the voice and test it in JarvisHA.
