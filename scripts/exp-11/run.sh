#!/usr/bin/env bash
# The matrix printed by --plan is the same array traversed by --run.
set -euo pipefail
# The controller repeats whole sweeps so each collector sees its original matrix.
if [[ ${1:-} == --single-sweep ]]; then
    shift
elif [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo 'Use --iterations N (default 1), --type2-mask 0|3 (default 3), or --run --resume-campaign PATH.'
elif [[ ${1:-} != --plot ]]; then
    exec python3 -B "$(dirname -- "$0")/../run_cmdc.py" --experiment exp-11 "$@"
fi
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ae=$(cd -- "$here/../.." && pwd)
lib=$ae/software/cmdc
action=plan
backends=(ucr-dsa type2)
batches=(64 256 512)
databases=(redis memcached tarantool)
workloads=(au cu)
reset=()
usage() {
    cat <<'HELP'
run.sh [--plan|--run] [--backend all|ucr-dsa|type2] [--db all|redis|memcached|tarantool]
       [--batch all|64|256|512] [--workload both|a|c] [--shared-reset-confirmed]
Defaults to an offline plan with 36 cases per pass. Hardware setup and tests require --run.
HELP
}
while (($#)); do
    case $1 in
        --plan) action=plan; shift ;;
        --run) action=run; shift ;;
        --shared-reset-confirmed) reset=(--shared-reset-confirmed); shift ;;
        --backend)
            case ${2:-} in ucr-dsa|type2) backends=("$2");; all) backends=(ucr-dsa type2);; *) usage >&2; exit 2;; esac
            shift 2 ;;
        --db)
            case ${2:-} in redis|memcached|tarantool) databases=("$2");; all) databases=(redis memcached tarantool);; *) usage >&2; exit 2;; esac
            shift 2 ;;
        --batch)
            case ${2:-} in 64|256|512) batches=("$2");; all) batches=(64 256 512);; *) usage >&2; exit 2;; esac
            shift 2 ;;
        --workload)
            case ${2:-} in a|au) workloads=(au);; c|cu) workloads=(cu);; both) workloads=(au cu);; *) usage >&2; exit 2;; esac
            shift 2 ;;
        -h|--help) usage; exit ;;
        *) usage >&2; exit 2 ;;
    esac
done
mode_for() { case $1 in ucr-dsa) echo 4 ;; type2) echo 82 ;; esac; }
matrix() {
    printf 'backend\tmode\touter_pages\tdatabase\tworkload\tclient_threads\trecords\toperations\ttarget_ops_s\tmanager_core\tmanager_cpu_node\tmanager_memory_node\tmanager_policy\ttracker_period\n'
    for backend in "${backends[@]}"; do
        for batch in "${batches[@]}"; do
            for db in "${databases[@]}"; do
                threads=8
                if [[ $db == memcached ]]; then threads=6; fi
                for workload in "${workloads[@]}"; do
                    printf '%s\t%s\t%s\t%s\t%s\t%s\t6000000\t6000000\t55000\t31\t1\t1\tfixed\t32\n' "$backend" "$(mode_for "$backend")" "$batch" "$db" "$workload" "$threads"
                done
            done
        done
    done
}
if [[ $action == plan ]]; then matrix; exit; fi
source "$ae/scripts/setup/cmdc/fig11-platform.sh"
check_fig11_platform
exec {sweep_lock}>/run/lock/hpca2027-cmd-ae.lock
flock -n "$sweep_lock" || { echo 'Another AE sweep is active' >&2; exit 1; }
mkdir -p "${CMD_AE_RESULTS:-$ae/results}/exp-11"
out=$(mktemp -d "${CMD_AE_RESULTS:-$ae/results}/exp-11/sweep-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
chmod 755 "$out"
printf 'Results under %s\n' "$out"
matrix > "$out/matrix.tsv"
cat /proc/cmdline > "$out/boot_cmdline.txt"
uname -a > "$out/kernel.txt"
release=$(uname -r)
printf '%s\n' "$release" > "$out/kernel-release.txt"
if [[ -r /proc/cxl_buffer_node ]]; then
    cat /proc/cxl_buffer_node > "$out/cxl-buffer-node.txt"
else
    printf '2 (fixed in baseline)\n' > "$out/cxl-buffer-node.txt"
fi
# Verify the bundled software and immutable input before touching the hardware.
(cd "$ae/scripts" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/assets" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/software" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/kernel" && sha256sum -c SHA256SUMS)
cp "$ae/scripts/SHA256SUMS" "$out/scripts_sha256.txt"
cp "$ae/software/SHA256SUMS" "$out/software_sha256.txt"
cp "$ae/assets/SHA256SUMS" "$out/assets_sha256.txt"
cp "$ae/kernel/SHA256SUMS" "$out/kernel_patch_sha256.txt"
if [[ -r /boot/config-$release ]]; then cp "/boot/config-$release" "$out/kernel.config"; fi
lscpu > "$out/lscpu.txt"
numactl --hardware > "$out/numa.txt"
dpkg-query -W redis-server memcached tarantool bpftrace > "$out/package_versions.txt" 2>&1 || true
required=(sudo python3 bpftrace java pqos numactl numastat cgconfigparser cgexec rdmsr wrmsr modprobe modinfo insmod cmake make c++ cc flock setsid taskset)
for db in "${databases[@]}"; do
    case $db in redis) required+=(redis-server redis-cli);; memcached) required+=(memcached);; tarantool) required+=(tarantool); python3 -c 'import yaml';; esac
done
for backend in "${backends[@]}"; do if [[ $backend == ucr-dsa ]]; then required+=(accel-config); fi; done
for program in "${required[@]}"; do command -v "$program" >/dev/null || { echo "Missing $program" >&2; exit 1; }; done
bash "$ae/scripts/setup/build-helpers.sh" > "$out/build.log" 2>&1
sha256sum "$ae/build/cmdc/page_migrate.ko" "$ae/build/cmdc/m5_manager" "$ae/build/cmdc/"{m5_observe,m5_migration_check} > "$out/helper_sha256.txt"
checks=$ae/build/cmdc
for backend in "${backends[@]}"; do
    mode=$(mode_for "$backend")
    mkdir -p "$out/$backend/checks"
    setup=(bash "$ae/scripts/setup/system.sh" --backend "$backend" --apply)
    # The direct checker restores the outer batch on exit. The manager smoke requires the existing batch.
    "${setup[@]}" --batch 64 "${reset[@]}" > "$out/$backend/checks/setup-64.log" 2>&1
    reset=()
    for batch in "${batches[@]}"; do
        "$checks/m5_migration_check" --tracker-disabled --mode "$mode" --batch-size "$batch" --concurrent-writer > "$out/$backend/checks/direct-$batch.log" 2>&1
    done
    for phase in tracking-only promotion; do
        python3 "$lib/m5_migration_check/run_manager_smoke.py" "--$phase" --mode "$mode" --batch-size 64 --manager-policy fixed --output-dir "$out/$backend/checks/$phase" > "$out/$backend/checks/$phase.log" 2>&1
    done
    for batch in "${batches[@]}"; do
        group="$out/$backend/batch-$batch"
        mkdir -p "$group"
        "${setup[@]}" --batch "$batch" > "$group/setup.log" 2>&1
        for db in "${databases[@]}"; do
            bench=$db
            if [[ $db == memcached ]]; then bench=mcd; fi
            for workload in "${workloads[@]}"; do
                echo "Running $backend batch $batch $db $workload"
                CMD_AE_POOLED_LATENCY=1 bash "$lib/testing_scripts/test_page_mig/run_case.sh" "$bench" "$mode" "$batch" "$workload" "$group" static_m5 fixed
                printf '%s\t%s\t%s\t%s\n' "$backend" "$batch" "$db" "$workload" >> "$out/completed.tsv"
            done
        done
    done
done
python3 "$here/collect.py" "$out"
echo "Completed $(wc -l < "$out/completed.tsv") cases under $out"
