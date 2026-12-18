#!/usr/bin/env bash
set -euo pipefail
# The controller repeats whole sweeps so each collector sees its original matrix.
if [[ ${1:-} == --single-sweep ]]; then
    shift
elif [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo 'Use --iterations N (default 1), --type2-mask 0|3 (default 3), or --run --resume-campaign PATH.'
elif [[ ${1:-} != --plot ]]; then
    exec python3 -B "$(dirname -- "$0")/../run_cmdc.py" --experiment exp-10c "$@"
fi
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
export PYTHONDONTWRITEBYTECODE=1
if [[ ${1-} == --plot ]]; then
    [[ $# -ge 2 ]] || { echo "usage: $0 --plot SWEEP_DIRECTORY [-o PNG]" >&2; exit 2; }
    exec python3 "$here/plot.py" "${@:2}"
fi
exec python3 "$here/sweep.py" "$@"
