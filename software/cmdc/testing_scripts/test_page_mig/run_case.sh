#!/usr/bin/env bash
# Internal measured case shared by the public experiment runners.
set -euo pipefail
shopt -s nullglob
(( $# >= 5 && $# <= 7 )) || { echo 'Expected DB mode outer workload output_root [policy [adaptive|fixed]]' >&2; exit 2; }
benchmark=$1 mode=$2 batch_size=$3 workload=$4 output_root=$5
[[ $benchmark == redis || $benchmark == mcd || $benchmark == tarantool ]] || exit 2
case $benchmark:$mode:$batch_size in
    *:0:1|*:0:512|redis:16:512|redis:66:512) ;;
    *:4:64|*:4:256|*:4:512|*:82:64|*:82:256|*:82:512) ;;
    *) exit 2 ;;
esac
[[ $workload == au || $workload == cu ]] || exit 2
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd -- "$script_dir/../.." && pwd)
ae=$(cd -- "$repo_dir/../.." && pwd)
export YCSB_HOME="$ae/software/ycsb" TARANTOOL_DSA_SMOKE=0
export CMD_AE_SERVICE_USER="${SUDO_USER:-nobody}"
if [[ $CMD_AE_SERVICE_USER == root ]]; then export CMD_AE_SERVICE_USER=nobody; fi
policy=${6:-static_m5}
export CMD_AE_MANAGER_POLICY=${7:-adaptive}
[[ $CMD_AE_MANAGER_POLICY == adaptive || ( $CMD_AE_MANAGER_POLICY == fixed && $policy == static_m5 ) ]] || exit 2
[[ $policy == static_m5 || ( $policy == damon && $benchmark != redis && ( $mode == 0 || $mode == 82 ) ) ]] || exit 2
device=dsa0 chunk_pages=32 ready_timeout=180
die() { echo "$*" >&2; exit 1; }
show_command() { printf '%q ' "$@"; printf '\n'; }
profile_script=$script_dir/profile.sh
backend=dsa
validator=$script_dir/validate_dsa_timing.py
if [[ $mode == 0 || $mode == 16 ]]; then
    backend=cpu
    validator=$script_dir/validate_cpu.py
elif [[ $mode == 66 || $mode == 82 ]]; then
    backend=cxl
    validator=$script_dir/validate_type2_timing.py
fi
assert_damon_idle()
{
    local path state rc process
    [[ -d /sys/kernel/mm/damon/admin/kdamonds ]] || die "DAMON sysfs interface is unavailable"
    for path in /sys/kernel/mm/damon/admin/kdamonds/[0-9]*/state; do
        [[ -r $path ]] || die "cannot determine DAMON state at $path"
        state=$(cat -- "$path")
        [[ $state == off ]] || die "DAMON state is $state at $path; no policy was stopped"
    done
    for path in /sys/kernel/debug/damon/monitor_on \
                /sys/kernel/debug/damon/monitor_on_DEPRECATED \
                /sys/kernel/debug/damon/*/monitor_on \
                /sys/module/damon_*/parameters/enabled \
                /sys/module/damon_*/parameters/enable; do
        [[ -f $path ]] || continue
        [[ -r $path ]] || die "cannot read DAMON state: $path; use sudo bash scripts/setup/system.sh --inspect for the read-only preflight"
        state=$(cat -- "$path")
        case $state in
            off|N|n|0) ;;
            *) die "DAMON state is $state at $path; no policy was stopped" ;;
        esac
    done
    if pgrep -x 'kdamond.*' >/dev/null; then
        die "a kdamond thread is active; no policy was stopped"
    else
        rc=$?
        ((rc == 1)) || die "could not check for active kdamond threads"
    fi
    if pgrep -x m5_manager >/dev/null; then
        die "m5_manager is active; stop the other experiment before launching this runner"
    else
        rc=$?
        ((rc == 1)) || die "could not check for active m5_manager processes"
    fi
    # pgrep -x uses Linux's 15-byte comm field, including its truncation.
    # These checks run before a workload starts; the shared experiment lock
    # also excludes cooperating correctness/observation harnesses during runs.
    for process in m5_migration_ch m5_observe redis-server memcached tarantool; do
        if pgrep -x "$process" >/dev/null; then
            die "$process is active; finish the correctness/observation check first"
        else
            rc=$?
            ((rc == 1)) || die "could not check for active $process processes"
        fi
    done
}

exec {run_lock}>/run/lock/page_mig_testing.lock
flock -n "$run_lock" || die 'Another migration test owns the experiment lock'
assert_damon_idle
# The public sweep sets the backend and outer batch before each measured group.
python3 "$script_dir/check_static_m5.py" --require-idle --mode "$mode" --batch-size "$batch_size" --device "$device" >/dev/null
run_root="$output_root/$benchmark"
result_dir="$run_root/${workload}_iter0"
mkdir -p -- "$run_root"
mkdir -- "$result_dir"
run_tag="${backend}_${benchmark}_${batch_size}_$workload"
{
    printf 'kernel=%s\nboot_id=%s\nboot_cmdline=%s\n' "$(uname -r)" "$(cat /proc/sys/kernel/random/boot_id)" "$(cat /proc/cmdline)"
    printf 'policy=%s\nmode=%s\nbatch_size=%s\niterations=1\nbenchmark=%s\ncopy_backend=%s\n' "$policy" "$mode" "$batch_size" "$benchmark" "$backend"
    if [[ $policy == static_m5 ]]; then
        python3 -B "$script_dir/manager_profile.py" metadata
    else
        printf 'damon_preset=test_p10.json\n'
    fi
    printf 'target_node=0\nsource_node=2\nqps=55000\n'
    printf 'recordcount=6000000\noperationcount=6000000\nsmoke=0\n'
    if [[ $policy == static_m5 && $benchmark != redis ]]; then printf 'manager_lead_seconds=5\n'; fi
    case $benchmark in
        redis) printf 'client_threads=8\nclient_cpus=19-30\nserver_cpus=0\nmanager_query_delay_seconds=10\n' ;;
        mcd) printf 'client_threads=6\nclient_cpus=25-30\nserver_threads=4\nserver_cpus=0-3\npolicy_lead_seconds=5\n' ;;
        tarantool) printf 'client_threads=8\nclient_cpus=21-30\nserver_cpus=0-3\npolicy_lead_seconds=5\n' ;;
    esac
    if [[ $mode == 4 ]]; then
        printf 'device=dsa0\nwq_size=128\nchunk_pages=32\ncopy_schedule=whole_eligible_batch\nchunk_pages_scope=optimized_path_only\n'
    elif [[ $mode == 16 ]]; then
        printf 'copy_schedule=split_unmap_cpu\n'
    elif [[ $mode == 0 ]]; then
        printf 'copy_schedule=ordinary_cpu\n'
    else
        printf 'completion_group_pages=32\ncopy_schedule=copy_remap_pipeline\n'
    fi
} > "$result_dir/metadata.txt"
# Common across AU/CU. Validators take this file from the parent directory.
cp "$result_dir/metadata.txt" "$run_root/run_metadata.txt"
cp "$ae/assets/ycsb/workloads/workload$workload" "$run_root/"
capture_queue()
{
    local path attr
    for path in /sys/bus/dsa/devices/"$device" \
                /sys/bus/dsa/devices/wq"${device#dsa}".* \
                /sys/bus/dsa/devices/engine"${device#dsa}".*; do
        printf '[%s]\n' "${path##*/}"
        for attr in state type mode driver_name name numa_node size group_id \
                    max_batch_size max_transfer_size block_on_fault clients; do
            if [[ -r $path/$attr ]]; then
                printf '%s=%s\n' "$attr" "$(cat -- "$path/$attr")"
            fi
        done
        if [[ -L $path/driver ]]; then
            printf 'bound_driver=%s\n' "$(readlink -f -- "$path/driver")"
        fi
    done
}

summarize_copy()
{
    python3 - "$1" "$2" "$backend" <<'PY'
import json, pathlib, sys
directory = pathlib.Path(sys.argv[1])
result = {"profile_exit_status": int(sys.argv[2]), "valid": False}
keys = ("cpu_pages", "cxl_pages", "dsa_pages", "fallback_batches", "fallback_pages", "copy_errors")
try:
    def counters(name):
        rows = [line.split() for line in (directory / name).read_text().splitlines() if line.strip()]
        values = {name: int(value) for name, value in rows}
        return {key: values[key] for key in keys}
    before = counters("migrate_copy_before.txt")
    after = counters("migrate_copy_after.txt")
    delta = {key: after[key] - before[key] for key in keys}
    result.update(before=before, after=after, delta=delta)
    errors = []
    if result["profile_exit_status"]:
        errors.append("profile failed")
    if any(value < 0 for value in delta.values()):
        errors.append("copy counters decreased")
    selected = sys.argv[3] + "_pages"
    if sys.argv[3] != 'cpu' and delta[selected] <= 0:
        errors.append("no selected-engine copies were recorded")
    forbidden = ("cpu_pages", "cxl_pages", "fallback_batches", "fallback_pages", "copy_errors")
    if sys.argv[3] == 'cpu':
        forbidden = keys
    if sys.argv[3] == 'cxl':
        # Type2 rejects groups of 1..3 pages; accept only that explicit fallback,
        # never missing-provider, busy-provider or hardware-error CPU recovery.
        from parse_log import parse_lines
        raw = parse_lines((directory/'log_time.txt').read_text().splitlines(), 32).counters
        tiny = int(raw['offload_issue_too_small_cnt'])
        if not (delta['fallback_batches'] == tiny and
                delta['cpu_pages'] == delta['fallback_pages'] and
                tiny <= delta['fallback_pages'] <= 3*tiny):
            errors.append('CPU fallback is not fully explained by Type2 groups below four pages')
        result['tiny_group_fallback_batches'] = tiny
        forbidden = ('dsa_pages', 'copy_errors')
    for name in forbidden:
        if delta[name] != 0:
            errors.append(name + " changed")
    result.update(valid=not errors, errors=errors)
except (OSError, ValueError, KeyError) as error:
    result["errors"] = [str(error)]
print(json.dumps(result, indent=2, sort_keys=True))
raise SystemExit(0 if result["valid"] else 1)
PY
}

profile_pid=
stop_profile()
{
    if [[ -n $profile_pid ]]; then
        kill -TERM -- "-$profile_pid" 2>/dev/null || true
        wait "$profile_pid" 2>/dev/null || true
        profile_pid=
    fi
}
finish_runner()
{
    local status=$?
    trap - EXIT
    trap '' INT TERM
    stop_profile
    exit "$status"
}
trap finish_runner EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd -- "$script_dir"
if [[ $backend == dsa ]]; then capture_queue > "$result_dir/dsa_queue.txt"; fi
python3 "$script_dir/check_static_m5.py" --require-idle --mode "$mode" --batch-size "$batch_size" --device "$device" > "$result_dir/static_m5_preflight.json"
python3 "$script_dir/type2_options.py" "$result_dir" before "$mode"
trace_faults=1
if [[ ${CMD_AE_LATENCY_ONLY:-0} == 1 ]]; then trace_faults=0; fi
profile_args=(env DSA_TEST=1 "CMD_AE_TRACE_FAULTS=$trace_faults" "DSA_EXPECTED_BATCH=$batch_size" "DSA_EXPECTED_MODE=$mode" "DSA_EXPECTED_CHUNK=$chunk_pages" "DSA_DEVICE=$device"
              "PROFILE_RESULT_DIR=$result_dir" "PROFILE_RUN_TAG=$run_tag" "REDIS_READY_TIMEOUT=$ready_timeout"
              bash "$profile_script" "$policy" "$benchmark" 0 "$workload")
show_command "${profile_args[@]}" > "$result_dir/command.txt"
profile_status=0
setsid --wait "${profile_args[@]}" > "$result_dir/profile.log" 2>&1 &
profile_pid=$!
wait "$profile_pid" || profile_status=$?
profile_pid=
summarize_copy "$result_dir" "$profile_status" > "$result_dir/copy_summary.json" || die "Copy/profile validation failed in $result_dir"
python3 "$validator" "$run_root" --result-dir "$result_dir" > "$result_dir/timing_validation.log"
assert_damon_idle
python3 "$script_dir/check_static_m5.py" --require-idle --mode "$mode" --batch-size "$batch_size" --device "$device" > "$result_dir/static_m5_postflight.json"
python3 "$script_dir/type2_options.py" "$result_dir" after "$mode"
summary_args=()
if [[ ${CMD_AE_LATENCY_ONLY:-0} == 1 || ${CMD_AE_POOLED_LATENCY:-0} == 1 ]]; then summary_args+=(--pooled); fi
python3 "$script_dir/summarize.py" "$result_dir" "$workload" "${summary_args[@]}"
