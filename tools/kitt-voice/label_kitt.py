#!/usr/bin/env python3
"""Label the KITT speaker inside each diarized episode.

Diarization says which time ranges belong to the same voice, but not which
voice is which. The script answers that: KITT talks TO Michael and says the
name; Michael talks TO KITT and says "KITT". So, per episode, the speaker who
says "Michael" and never says "KITT" is KITT.

The text comes from the transcripts already collected (`data/segments/`), mapped
onto the diarization turns by overlap -- no second transcription pass.

    python3 label_kitt.py --episode <id>
    python3 label_kitt.py --all

Output: data/kitt/<episode>.jsonl   ({start, end, text} runs of the KITT voice)
        data/kitt/<episode>.report.json  (per-speaker counts, for checking)
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

import pipeline as pl

DIAR = pl.DATA / "diar"
KITT = pl.DATA / "kitt"

KITT_RE = re.compile(r"\bmichael\b", re.I)              # KITT addresses Michael
MICH_RE = re.compile(r"\bkitt\b|\bkit\b", re.I)          # Michael addresses KITT
KITT_HINTS = ["affirmative", "my sensors", "my scanner", "sensors indicate",
              "turbo boost", "i compute", "my analysis", "my circuits",
              "my programming", "negative", "i'm afraid", "my memory"]


def load_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for line in p.open():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def text_for(turns: list[dict], segs: list[dict]) -> None:
    """Give every diar turn the transcript of the segments it overlaps most."""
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


def runs(turns: list[dict], min_gap: float = 0.25) -> list[dict]:
    """Merge neighbouring turns of one speaker into speaking runs."""
    out = []
    for t in sorted(turns, key=lambda x: x["start"]):
        if out and out[-1]["speaker"] == t["speaker"] and t["start"] - out[-1]["end"] <= min_gap:
            out[-1]["end"] = t["end"]
            if t.get("text"):
                out[-1]["text"] = (out[-1]["text"] + " " + t["text"]).strip()
        else:
            out.append({"speaker": t["speaker"], "start": t["start"], "end": t["end"],
                        "text": t.get("text", "")})
    return out


def score_episode(ident: str) -> dict | None:
    turns = load_jsonl(DIAR / f"{ident}.jsonl")
    segs = load_jsonl(pl.SEGS / f"{ident}.jsonl")
    if not turns or not segs:
        return None
    text_for(turns, segs)
    rs = runs(turns)

    stat = defaultdict(lambda: {"secs": 0.0, "kitt_name": 0, "mich_name": 0, "hint": 0, "runs": 0})
    for r in rs:
        s = stat[r["speaker"]]
        s["secs"] += r["end"] - r["start"]
        s["runs"] += 1
        t = r["text"].lower()
        s["kitt_name"] += len(KITT_RE.findall(t))
        s["mich_name"] += len(MICH_RE.findall(t))
        s["hint"] += sum(t.count(h) for h in KITT_HINTS)

    # KITT = high "Michael" rate, low "KITT" rate, enough speech
    best, best_score = None, -1e9
    for spk, s in stat.items():
        mins = max(s["secs"] / 60.0, 0.01)
        if mins < 1.0:
            continue
        sc = (s["kitt_name"] * 2.0 + s["hint"] * 0.5 - s["mich_name"] * 2.0) / mins
        if sc > best_score:
            best, best_score = spk, sc
    if best is None:
        return None

    keep = [r for r in rs if r["speaker"] == best and (r["end"] - r["start"]) >= 0.8]
    KITT.mkdir(parents=True, exist_ok=True)
    with (KITT / f"{ident}.jsonl").open("w") as fh:
        for r in keep:
            fh.write(json.dumps({"start": round(r["start"], 3), "end": round(r["end"], 3),
                                 "text": r["text"]}) + "\n")
    report = {
        "episode": ident,
        "kitt_speaker": best,
        "kitt_min": round(sum(r["end"] - r["start"] for r in keep) / 60.0, 1),
        "speakers": {str(k): {"min": round(v["secs"] / 60.0, 1), "runs": v["runs"],
                              "michael_name": v["kitt_name"], "kitt_name": v["mich_name"],
                              "hints": v["hint"]}
                     for k, v in sorted(stat.items())},
    }
    (KITT / f"{ident}.report.json").write_text(json.dumps(report, indent=2))
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)

    eps = [args.episode] if args.episode else sorted(p.stem for p in DIAR.glob("*.jsonl"))
    for ident in eps:
        rep = score_episode(ident)
        if rep is None:
            print(f"{ident}: no data")
            continue
        print(f"{ident}: KITT=speaker {rep['kitt_speaker']} ({rep['kitt_min']} min), "
              f"{len(rep['speakers'])} speakers")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
