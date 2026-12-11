#!/bin/sh
# usage: launch.sh <lane> [extra wide.py args]
set -eu
cd "$(dirname "$0")"
. /data/env.sh
. /data/lobu-env.sh
export DOLPHINBENCH_AGENT_IMAGE=sha256:613106c46e7ce9c957e456c1b21958338bdf28918bf89ef29ae53ffeaf45e3a7
export DOLPHINBENCH_APP_PYTHON=/data/runs/paired-budget-v3-appenv-20261207/bin/python
export DOLPHINBENCH_TEST_RETRIES=1
lane=$1; shift
mkdir -p "lane-$lane"
nohup /data/controller/bin/python -u wide.py "$PWD/lane-$lane" "$@" >> "lane-$lane/worker.log" 2>&1 </dev/null &
echo "$!" > "lane-$lane/worker.pid"
echo "lane $lane pid $!"
