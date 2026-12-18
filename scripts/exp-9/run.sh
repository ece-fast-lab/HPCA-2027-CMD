#!/usr/bin/env bash
set -euo pipefail
# The controller repeats whole sweeps so each collector sees its original matrix.
if [[ ${1:-} == --single-sweep ]]; then
    shift
elif [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo 'Use --iterations N (default 1), --type2-mask 0|3 (default 3), or --run --resume-campaign PATH.'
elif [[ ${1:-} != --plot ]]; then
    exec python3 -B "$(dirname -- "$0")/../run_cmdc.py" --experiment exp-9 "$@"
fi
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ae=$(cd -- "$here/../.." && pwd)
lib=$ae/software/cmdc
action=plan
if [[ ${1:-} == --plot ]]; then
    [[ $# == 2 && -f $2/matrix.tsv ]] || { echo "Usage: run.sh --plot SWEEP_DIRECTORY" >&2; exit 2; }
    python3 "$here/collect.py" "$2"
    exec python3 "$here/plot.py" "$2"
fi
cases=(ucr-1 ucr-512 cpu-unmap-512 type2-remap type2-both)
workloads=(au cu)
repetitions=1
reset=()
usage() {
    cat <<'HELP'
run.sh [--plan|--run] [--case all|ucr-1|ucr-512|cpu-unmap-512|type2-remap|type2-both]
       [--workload both|au|cu] [--repetitions N] [--shared-reset-confirmed]
run.sh --plot SWEEP_DIRECTORY
Rebuild both CSVs and all three PNGs from a completed sweep.
Print the Redis matrix by default. --run performs setup and measures the selected rows.
HELP
}
while (($#)); do
    case $1 in
        --plan|--run) action=${1#--}; shift ;;
        --case)
            case ${2:-} in
                all) cases=(ucr-1 ucr-512 cpu-unmap-512 type2-remap type2-both) ;;
                ucr-1|ucr-512|cpu-unmap-512|type2-remap|type2-both) cases=("$2") ;;
                *) usage >&2; exit 2 ;;
            esac
            shift 2 ;;
        --workload)
            case ${2:-} in both) workloads=(au cu);; au|cu) workloads=("$2");; *) usage >&2; exit 2;; esac
            shift 2 ;;
        --repetitions)
            [[ ${2:-} =~ ^[1-9][0-9]{0,3}$ ]] || { usage >&2; exit 2; }
            repetitions=$2; shift 2 ;;
        --shared-reset-confirmed) reset=(--shared-reset-confirmed); shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
matrix() {
    local selection mode batch rep workload availability
    printf 'case\tmode\touter_pages\tworkload\titeration\tavailability\n'
    for selection in "${cases[@]}"; do
        availability=available
        case $selection in
            ucr-1) mode=0; batch=1 ;;
            ucr-512) mode=0; batch=512 ;;
            cpu-unmap-512) mode=16; batch=512 ;;
            type2-remap) mode=66; batch=512 ;;
            type2-both) mode=82; batch=512 ;;
        esac
        for ((rep=1; rep<=repetitions; rep++)); do
            for workload in "${workloads[@]}"; do
                printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$selection" "$mode" "$batch" "$workload" "$rep" "$availability"
            done
        done
    done
}
if [[ $action == plan ]]; then matrix; exit; fi

started=$SECONDS
python3 -c "import matplotlib.pyplot" || { echo "exp-9 requires Python Matplotlib" >&2; exit 1; }
die() { echo "$*" >&2; exit 1; }
source "$ae/scripts/setup/cmdc/fig11-platform.sh"
check_fig11_platform
[[ -r /sys/devices/system/node/node2/meminfo ]] &&
    awk '$3=="MemTotal:" && $4>0 {found=1} END {exit !found}' /sys/devices/system/node/node2/meminfo ||
    die 'CXL node 2 must be online and have memory before starting Redis'
for program in bpftrace java redis-cli redis-server numactl pqos cgexec; do
    command -v "$program" >/dev/null || die "Missing $program"
done
bpftrace -l 'kprobe:migration_entry_wait' | grep -Fx 'kprobe:migration_entry_wait' >/dev/null ||
    die 'migration_entry_wait kprobe unavailable'
exec {lock}>/run/lock/hpca2027-cmd-ae.lock
flock -n "$lock" || die 'Another AE sweep is active'
(cd "$ae/scripts" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/assets" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/software" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/kernel" && sha256sum -c --quiet SHA256SUMS)
mkdir -p "${CMD_AE_RESULTS:-$ae/results}/exp-9"
out=$(mktemp -d "${CMD_AE_RESULTS:-$ae/results}/exp-9/sweep-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
chmod 755 "$out"
echo "Results under $out"
matrix > "$out/matrix.tsv"
cp "$ae/scripts/SHA256SUMS" "$out/scripts_sha256.txt"
cp "$ae/software/SHA256SUMS" "$out/software_sha256.txt"
uname -r > "$out/kernel.txt"
cat /proc/cmdline > "$out/boot_cmdline.txt"
numactl --hardware > "$out/numa.txt"
bpftrace --version > "$out/bpftrace_version.txt"
bash "$ae/scripts/setup/build-helpers.sh" > "$out/build.log" 2>&1
printf 'phase\tcase\tworkload\trepetition\telapsed_s\n' > "$out/timings.tsv"
record_time() {
    printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "$((SECONDS - $5))" >> "$out/timings.tsv"
}
record_time preflight - - - "$started"
previous=
while IFS=$'\t' read -r selection mode batch workload rep availability; do
    [[ $availability == available ]] || die "Unexpected availability for $selection"
    root="$out/$selection/rep-$rep"
    mkdir -p "$root"
    if [[ $selection != "$previous" ]]; then
        stage_start=$SECONDS
        python3 "$ae/scripts/setup/cmdc/setup_m5_dsa.py" --mode "$mode" --batch-size "$batch" --platform-tuning \
            --kernel-tree "$lib" --log-dir "$out/$selection/setup" --apply "${reset[@]}" </dev/null \
            > "$out/$selection/setup.log" 2>&1
        reset=()
        record_time setup "$selection" - - "$stage_start"
        previous=$selection
    fi
    echo "Running $selection $workload repetition $rep"
    stage_start=$SECONDS
    CMD_AE_LATENCY_ONLY=0 CMD_AE_POOLED_LATENCY=1 bash "$lib/testing_scripts/test_page_mig/run_case.sh" redis "$mode" "$batch" "$workload" "$root" </dev/null
    record_time measure "$selection" "$workload" "$rep" "$stage_start"
    printf '%s\t%s\t%s\n' "$selection" "$workload" "$rep" >> "$out/completed.tsv"
done < <(tail -n +2 "$out/matrix.tsv")
stage_start=$SECONDS
python3 "$here/collect.py" "$out"
python3 "$here/plot.py" "$out"
record_time collect_and_plot - - - "$stage_start"
record_time total - - - "$started"
echo "Results under $out: faults.csv, latency.csv, result-9{a,b,c}.png and timings.tsv"
