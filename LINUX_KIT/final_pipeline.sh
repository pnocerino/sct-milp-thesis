#!/usr/bin/env bash
# Final campaign pipeline on Linux: config -> generation -> synthesis -> acceptance -> MILP (LINUX_KIT/final_pipeline.py).
# usage: bash LINUX_KIT/final_pipeline.sh pilot|full|smoke [WORKERS]   WORKERS = MILP processes in parallel (Gurobi,
#        Threads = 1); default: milp.workers of final_config.json (14)
# Runs in the background (setsid nohup: survives the logout); launch the SAME command again to resume after a stop or a
# reboot: what is done is skipped, what was interrupted is redone. Folder of the results: CAMPAIGN/<mode>.
#   state:  python3 LINUX_KIT/status.py [ROOT]      log: tail -f ROOT/logs/pipeline.log
#   stop (clean: the running candidate and MILP runs finish):  touch ROOT/STOP
#   stop (now: the children are killed, they are redone at the next start):  kill -TERM $(cat ROOT/final_pipeline.pid)
# environment: PYTHON (default python3), FINAL_JAVA_OPTIONS (default from final_config.json: "-Xmx32g -Xss4g"),
#   FINAL_SYNTH_WORKERS (bases in parallel in the synthesis), SUPREMICA_HOME, JJS, JAVA (default: found like check_env.sh).
# Needs the decisions of LINUX_KIT/final_config.json ("decisions"); pilot and smoke override some of them.
set -u
KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; CAMPAIGN="$(dirname "$KIT")"
[ $# -ge 1 ] || { sed -n '2,14p' "$0"; exit 1; }
MODE="$1"; WORKERS="${2:-}"
case "$MODE" in pilot|full|smoke) ;; *) echo "MODE must be pilot, full or smoke"; exit 1;; esac
PY="${PYTHON:-python3}"
ROOT="$CAMPAIGN/$MODE"; mkdir -p "$ROOT/logs"
first() { for c in "$@"; do [ -n "$c" ] && [ -e "$c" ] && { echo "$c"; return; }; done; }
SUP="${SUPREMICA_HOME:-$(first "$CAMPAIGN/../supremica/waters" "$CAMPAIGN/../../project/supremica/waters" "$HOME/thesis/project/supremica/waters" "$HOME/supremica/waters")}"
JJS="${JJS:-$(first "$(command -v jjs 2>/dev/null)" "$HOME"/jdk-11*/bin/jjs "$HOME"/jdk11*/bin/jjs)}"
JAVA="${JAVA:-$(first "$(dirname "${JJS:-/x}")/java" "$(command -v java 2>/dev/null)")}"
[ -f "${SUP:-/x}/Supremica.jar" ] || { echo "Supremica.jar not found (set SUPREMICA_HOME)"; exit 1; }
[ -x "${JJS:-/x}" ] && [ -x "${JAVA:-/x}" ] || { echo "jjs / java not found (bash LINUX_KIT/check_env.sh)"; exit 1; }
CFG="$CAMPAIGN/config/campaign.cfg"; sed -i 's/\r$//' "$CFG"
sed -i "s|^SUPREMICA_HOME=.*|SUPREMICA_HOME=$SUP|; s|^JJS=.*|JJS=$JJS|; s|^JAVA=.*|JAVA=$JAVA|" "$CFG"
find "$CAMPAIGN" -name '*.sh' -exec sed -i 's/\r$//' {} +
if [ -f "$ROOT/final_pipeline.pid" ] && kill -0 "$(cat "$ROOT/final_pipeline.pid")" 2>/dev/null; then
  echo "already running (pid $(cat "$ROOT/final_pipeline.pid")): $ROOT"; exit 1
fi
cd "$CAMPAIGN" || exit 1
# refuses to start (before the background) if the decisions of final_config.json are missing
"$PY" -c "import sys; sys.path.insert(0, 'LINUX_KIT'); import final_pipeline as f; f.load_config('$MODE')" || exit 2
setsid nohup "$PY" LINUX_KIT/final_pipeline.py --mode "$MODE" ${WORKERS:+--workers "$WORKERS"} \
  >> "$ROOT/logs/final_pipeline.out" 2>&1 < /dev/null &
echo "started $MODE (MILP workers: ${WORKERS:-from final_config.json}): pid $!, results in $ROOT"
echo "  state: $PY LINUX_KIT/status.py $ROOT      log: tail -f $ROOT/logs/pipeline.log"
