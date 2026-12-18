#!/usr/bin/env bash
set -euo pipefail
# The controller repeats whole sweeps so each collector sees its original matrix.
if [[ ${1:-} == --single-sweep ]]; then
    shift
elif [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo 'Use --iterations N (default 1), --type2-mask 0|3 (default 3), or --run --resume-campaign PATH.'
elif [[ ${1:-} != --plot ]]; then
    exec python3 -B "$(dirname -- "$0")/../run_cmdc.py" --experiment exp-10a "$@"
fi
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ae=$(cd -- "$here/../.." && pwd)
lib=$ae/software/cmdc
configs=(ucr-1 ucr-512 type2-512-both-opt)
policies=(damon m5)
databases=(memcached tarantool)
workloads=(au cu)
action=plan
reset=()
if [[ ${1:-} == --plot ]]; then
    [[ $# == 2 && -f $2/p99_99.csv ]] || { echo "Usage: run.sh --plot SWEEP_DIRECTORY" >&2; exit 2; }
    exec python3 "$here/plot.py" "$2"
fi
usage() {
    cat <<'HELP'
run.sh [--plan|--run] [--case ucr-1|ucr-512|type2-512-both-opt]
       [--policy damon|m5] [--db memcached|tarantool] [--workload a|c]
       [--shared-reset-confirmed]
Each pass covers up to 24 selected cases.
run.sh --plot SWEEP_DIRECTORY
Redraw result-10a.png from a completed sweep's p99_99.csv.
HELP
}
while (($#)); do
    case $1 in
        --plan|--run) action=${1#--}; shift ;;
        --case) case ${2:-} in ucr-1|ucr-512|type2-512-both-opt) configs=("$2");; *) usage >&2; exit 2;; esac; shift 2 ;;
        --policy) case ${2:-} in damon|m5) policies=("$2");; *) usage >&2; exit 2;; esac; shift 2 ;;
        --db) case ${2:-} in memcached|tarantool) databases=("$2");; *) usage >&2; exit 2;; esac; shift 2 ;;
        --workload) case ${2:-} in au|a) workloads=(au);; cu|c) workloads=(cu);; *) usage >&2; exit 2;; esac; shift 2 ;;
        --shared-reset-confirmed) reset=(--shared-reset-confirmed); shift ;;
        -h|--help) usage; exit ;;
        *) usage >&2; exit 2 ;;
    esac
done
matrix() {
    local config policy db wl mode batch
    printf 'case\tpolicy\tdatabase\tworkload\tmode\touter_pages\n'
    for config in "${configs[@]}"; do
        case $config in
            ucr-1) mode=0; batch=1 ;;
            ucr-512) mode=0; batch=512 ;;
            type2-512-both-opt) mode=82; batch=512 ;;
        esac
        for policy in "${policies[@]}"; do
            for db in "${databases[@]}"; do
                for wl in "${workloads[@]}"; do
                    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$config" "$policy" "$db" "$wl" "$mode" "$batch"
                done
            done
        done
    done
}
if [[ $action == plan ]]; then matrix; exit; fi
source "$lib/testing_scripts/test_page_mig/run_latency_sweep.sh"
