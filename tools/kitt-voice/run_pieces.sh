#!/bin/bash
# Grind the whole corpus through the two piece stages, resumably.
#   stage 1: resplit.py --all   (cut every segment at speaker changes)
#   stage 2: asr_pieces.py --all (transcribe every piece)
# Loops until no episode is left without stage "asr-pieces".
# Stop with: pkill -f resplit.py; pkill -f asr_pieces.py
cd /home/mark/git/JarvisHA/tools/kitt-voice || exit 1
BUDGET=${BUDGET:-3300}
LOG=/home/mark/kitt-voice/pieces.log
echo "=== $(date -Is) pieces driver start ===" >> "$LOG"

while true; do
  start=$(date +%s)
  python3 resplit.py --all      >> "$LOG" 2>&1
  python3 asr_pieces.py --all   >> "$LOG" 2>&1

  left=$(python3 - <<'PY'
import json
from pathlib import Path
st = json.loads(Path('/home/mark/kitt-voice/data/state.json').read_text())
print(sum(1 for v in st.values() if v.get('stage') != 'asr-pieces'))
PY
)
  echo "=== $(date -Is) pass done, $left episodes left ===" >> "$LOG"
  if [ "$left" -eq 0 ]; then
    echo "=== $(date -Is) ALL DONE ===" >> "$LOG"
    break
  fi
  now=$(date +%s)
  if [ $((now - start)) -lt 60 ]; then
    echo "=== no progress this pass, sleeping 300s ===" >> "$LOG"
    sleep 300
  fi
done
