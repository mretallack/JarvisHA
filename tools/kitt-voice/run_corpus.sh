#!/usr/bin/env bash
# Run the KITT corpus pipeline until every episode is segmented.
#
# Start it from a terminal, NOT from an agent turn: an agent's runtime does not
# outlive the turn, so anything an agent launches is killed when that turn ends.
#
#   nohup /home/mark/git/JarvisHA/tools/kitt-voice/run_corpus.sh >/dev/null 2>&1 &
#
# Progress:  python3 /home/mark/git/JarvisHA/tools/kitt-voice/pipeline.py status
# Log:       tail -f /home/mark/kitt-voice/logs/pipeline.log
# Stop:      pkill -f 'pipeline.py run'

set -u
PIPELINE=/home/mark/git/JarvisHA/tools/kitt-voice/pipeline.py
BUDGET=${BUDGET:-3300}   # seconds of work per pass

while true; do
    remaining=$(python3 "$PIPELINE" status | awk '/^episodes listed/{t=$4} /^segmented/{d=$3} END{print t-d+0}')
    if [ "${remaining:-0}" -le 0 ]; then
        echo "all episodes segmented"
        exit 0
    fi
    echo "--- $remaining episode(s) left, starting a $BUDGET s pass ---"
    nice -n 19 python3 "$PIPELINE" run --budget "$BUDGET"
done
