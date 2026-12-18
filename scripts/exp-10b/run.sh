#!/usr/bin/env bash
set -euo pipefail
# The controller repeats whole sweeps so each collector sees its original matrix.
if [[ ${1:-} == --single-sweep ]]; then
    shift
elif [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo 'Use --iterations N (default 1), --type2-mask 0|3 (default 3), or --run --resume-campaign PATH.'
elif [[ ${1:-} != --plot ]]; then
    exec python3 -B "$(dirname -- "$0")/../run_cmdc.py" --experiment exp-10b "$@"
fi
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ae=$(cd -- "$here/../.." && pwd)
lib=$ae/software/cmdc
batches=(64 256 512)
databases=(redis memcached tarantool)
policies=(m5)
workloads=(au cu)
action=plan
reset=()
if [[ ${1:-} == --plot ]]; then
    [[ $# -ge 2 && -f $2/p99_99.csv ]] || { echo "Usage: run.sh --plot SWEEP_DIRECTORY [--metric pooled|read]" >&2; exit 2; }
    exec python3 "$here/plot.py" "${@:2}"
fi
usage() {
    cat <<'HELP'
run.sh [--plan|--run] [--batch 64|256|512] [--db redis|memcached|tarantool]
       [--workload a|c] [--shared-reset-confirmed]
Each pass covers up to 18 static_m5 Type2 cases.
run.sh --plot SWEEP_DIRECTORY [--metric pooled|read]
Redraw result-10b.png from a completed sweep's p99_99.csv.
HELP
}
while (($#)); do
    case $1 in
        --plan|--run) action=${1#--}; shift ;;
        --batch) case ${2:-} in 64|256|512) batches=("$2");; *) usage >&2; exit 2;; esac; shift 2 ;;
        --db) case ${2:-} in redis|memcached|tarantool) databases=("$2");; *) usage >&2; exit 2;; esac; shift 2 ;;
        --workload) case ${2:-} in a|au) workloads=(au);; c|cu) workloads=(cu);; *) usage >&2; exit 2;; esac; shift 2 ;;
        --shared-reset-confirmed) reset=(--shared-reset-confirmed); shift ;;
        -h|--help) usage; exit ;;
        *) usage >&2; exit 2 ;;
    esac
done
matrix() {
    local batch db workload
    printf 'case\tpolicy\tdatabase\tworkload\tmode\touter_pages\n'
    for batch in "${batches[@]}"; do
        for db in "${databases[@]}"; do
            for workload in "${workloads[@]}"; do
                printf 'type2-%s-both-opt\tm5\t%s\t%s\t82\t%s\n' "$batch" "$db" "$workload" "$batch"
            done
        done
    done
}
if [[ $action == plan ]]; then matrix; exit; fi
source "$lib/testing_scripts/test_page_mig/run_latency_sweep.sh"
