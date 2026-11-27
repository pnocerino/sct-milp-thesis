#!/usr/bin/env bash
# Compositional supervisors from the Waters CLI: NAME.wmod -> OUT_DIR/NAME_comp.wmod (Linux twin of export_supervisors.cmd)
# usage: export_supervisors.sh NAME.wmod OUT_DIR [--gui-comp FILE] [--no-check]
# SUPREMICA_HOME and JAVA are read from CAMPAIGN/config/campaign.cfg; PYTHON (default python3) runs the merge.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CFG="$HERE/../../config/campaign.cfg"
[ -f "$CFG" ] || { echo "configuration file not found: $CFG"; exit 1; }
cfg() { grep -E "^$1=" "$CFG" | tail -n 1 | cut -d= -f2- | tr -d '\r'; }
SUPREMICA_HOME="$(cfg SUPREMICA_HOME)"; JAVA="$(cfg JAVA)"
[ $# -ge 2 ] || { echo "usage: export_supervisors.sh NAME.wmod OUT_DIR [--gui-comp FILE] [--no-check]"; exit 1; }
WMOD="$(realpath "$1")"; OUT="$(realpath -m "$2")"; NAME="$(basename "$WMOD" .wmod)"; shift 2
mkdir -p "$OUT"
"$JAVA" -Xmx2g -Djava.library.path="$SUPREMICA_HOME" -cp "$SUPREMICA_HOME/Supremica.jar" \
  net.sourceforge.waters.model.analysis.cli.CommandLineTool -comp -synth "$WMOD" -presel MustL -sel MinSync -q -stats \
  -o "$OUT/${NAME}_cli_supervisors.wmod" > "$OUT/${NAME}_comp_cli_synthesis_log.txt" || exit $?
exec "${PYTHON:-python3}" "$HERE/merge_cli_supervisors.py" --base "$WMOD" --sup "$OUT/${NAME}_cli_supervisors.wmod" \
  --out "$OUT/${NAME}_comp.wmod" "$@"
