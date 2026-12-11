#!/bin/bash
# Restart a lane that stopped on a judge or actor rate limit (429), after a pause. At most 8 restarts per lane.
cd /data/runs/lobu-pi-agent-20261211
declare -A tries
while true; do
  done_n=0
  for lane in 0 1 2 3 4; do
    f=lane-$lane/status.json; [ -f "$f" ] || continue
    if grep -q "\"stage\": \"completed\"" "$f"; then done_n=$((done_n+1)); continue; fi
    if grep -qE "\"stage\": \"(failed|partial)\"" "$f" && ! kill -0 "$(cat lane-$lane/worker.pid)" 2>/dev/null; then
      if grep -qE "429|Too Many Requests|rate.?limit" "$f" && [ "${tries[$lane]:-0}" -lt 8 ]; then
        tries[$lane]=$(( ${tries[$lane]:-0} + 1 ))
        echo "$(date -u +%H:%M) lane $lane restart ${tries[$lane]}"
        ./launch.sh $lane
      else
        echo "$(date -u +%H:%M) lane $lane stopped, not restarting: $(cut -c1-300 $f)"
      fi
    fi
  done
  [ "$done_n" = 5 ] && { echo "$(date -u +%H:%M) all completed"; exit 0; }
  sleep 300
done
