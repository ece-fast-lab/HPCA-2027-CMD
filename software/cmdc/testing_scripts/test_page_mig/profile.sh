#!/bin/bash

set -euo pipefail

# Enable command tracing when TRACE=1 is set in the environment.
if [[ "${TRACE:-0}" == "1" ]]; then
    set -x
fi

PROFILE_SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$PROFILE_SCRIPT_DIR"

[[ $# == 4 && ( $1 == static_m5 || ( $1 == damon && ( $2 == mcd || $2 == tarantool ) ) ) && $DSA_TEST == 1 ]] || { echo 'Expected static_m5|damon DB ITER au|cu' >&2; exit 2; }
export CMD_AE_POLICY=$1
CONFIG=$1 BENCH=$2 ITERATION=$3 WORKLOAD=$4
[[ $WORKLOAD == au || $WORKLOAD == cu ]] || exit 2
case $BENCH in
    mcd) exec python3 "$PROFILE_SCRIPT_DIR/mcd_dsa_profile.py" "$ITERATION" "$WORKLOAD" ;;
    tarantool) exec python3 "$PROFILE_SCRIPT_DIR/tarantool_dsa_profile.py" "$ITERATION" "$WORKLOAD" ;;
    redis) ;;
    *) exit 2 ;;
esac
source "$PROFILE_SCRIPT_DIR/../../config/env.sh"
DB_BENCH_PATH=../db_bench
REDIS_QPS=55000
config_name="${PROFILE_RUN_TAG:-${BENCH}_${CONFIG}}"
[[ $config_name =~ ^[a-zA-Z0-9_.-]+$ ]] || { echo 'Invalid PROFILE_RUN_TAG' >&2; exit 1; }
res_path="${PROFILE_RESULT_DIR:-./parse_log/${config_name}_${ITERATION}}"
mkdir -p "${res_path}"
# Paths remain valid inside run_in_dir and EXIT cleanup after a failed command.
res_path=$(cd "$res_path" && pwd)
if [[ ${DSA_TEST:-0} == 1 ]]; then
    for previous in migrate_copy_before.txt migrate_copy_after.txt profile_metadata.txt profile_exit_status fault.log; do
        [[ ! -e $res_path/$previous ]] || {
            echo "Refusing to overwrite an existing profile: $res_path/$previous" >&2
            exit 1
        }
    done
fi

QPS=""
profile_bpf_pid=

verify_dsa_settings() {
    [[ ${DSA_TEST:-0} == 1 ]] || return 0
    [[ $(cat /proc/cxl_migrate_mode) == 1 &&
       $(cat /proc/cxl_offload_mode) == "${DSA_EXPECTED_MODE:-84}" &&
       $(cat /proc/offload_migrate_batch_size) == "${DSA_EXPECTED_BATCH:-512}" ]] || {
        echo 'DSA migration selectors changed; refusing to continue this run.' >&2
        return 1
    }
    if [[ ${DSA_EXPECTED_MODE:-84} == 4 || ${DSA_EXPECTED_MODE:-84} == 84 ]]; then
        [[ $(cat /sys/module/idxd_migrate/parameters/chunk_pages) == "${DSA_EXPECTED_CHUNK:-16}" ]] || return 1
    fi
}

record_copy_group() {
    if [[ ${DSA_EXPECTED_MODE:-84} == 0 ]]; then
        printf 'copy_backend=cpu\ncopy_schedule=ordinary_cpu\nbackend_label=UCR-%s\n' "$DSA_EXPECTED_BATCH"
    elif [[ ${DSA_EXPECTED_MODE:-84} == 16 ]]; then
        printf 'copy_backend=cpu\ncopy_schedule=split_unmap_cpu\nbackend_label=CPU-split-unmap-512\n'
    elif [[ ${DSA_EXPECTED_MODE:-84} =~ ^(66|82)$ ]]; then
        printf 'copy_backend=cxl\ncompletion_group_pages=32\n'
    else
        printf 'dsa_chunk_pages=%s\n' "$(cat /sys/module/idxd_migrate/parameters/chunk_pages)"
    fi
}

set_proc_value() {
    local path="$1"
    local value="$2"
    sudo sh -c "echo ${value} > ${path}"
}

capture_stat_snapshot() {
    local suffix="$1"
    sudo cat /proc/interrupts >"${res_path}/interrupt_${suffix}.txt"
    sudo cat /proc/vmstat >"${res_path}/vmstat_${suffix}.txt"
    if [[ -r /proc/migrate_copy_stats ]]; then
        cat /proc/migrate_copy_stats >"${res_path}/migrate_copy_${suffix}.txt"
    elif [[ ${DSA_TEST:-0} == 1 ]]; then
        echo 'Missing /proc/migrate_copy_stats' >&2
        return 1
    fi
    if [[ ${DSA_TEST:-0} == 1 ]]; then
        local control pid
        {
            for control in cxl_migrate_mode cxl_offload_mode offload_migrate_batch_size; do
                printf '%s=' "$control"
                cat "/proc/$control"
            done
            record_copy_group
        } >"${res_path}/migration_settings_${suffix}.txt"
        if [[ $CONFIG == static_m5 ]]; then
            sudo python3 "$PROFILE_SCRIPT_DIR/check_static_m5.py" --require-idle \
                --mode "${DSA_EXPECTED_MODE:-84}" --batch-size "${DSA_EXPECTED_BATCH:-512}" --device "${DSA_DEVICE:-dsa0}" \
                >"${res_path}/static_m5_${suffix}.json"
        fi
        for pid in $(pgrep -x redis-server || true); do
            sudo cat "/proc/$pid/smaps_rollup" >"${res_path}/redis_${pid}_smaps_${suffix}.txt" 2>/dev/null || true
            numastat -p "$pid" >"${res_path}/redis_${pid}_numa_${suffix}.txt" 2>&1 || true
        done
    fi
}

record_interrupt_loaded() {
    local delay="$1"
    sleep "${delay}"
    capture_stat_snapshot "loaded"
}

start_bpf() {
    local target_pid deadline
    target_pid=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' \
        "$res_path/redis_server_identity.json")
    set +m
    setsid bpftrace -B none "$BPF_SCRIPT_DIR/fault-latency-kprobe.bt" "$target_pid" \
        >"$res_path/fault.log" 2>&1 &
    profile_bpf_pid=$!
    deadline=$((SECONDS + 30))
    until grep -Fq "Tracing page fault latency for PID $target_pid " "$res_path/fault.log"; do
        if ! kill -0 "$profile_bpf_pid" 2>/dev/null || ((SECONDS >= deadline)); then
            echo "Migration-entry probe failed to attach to Redis PID $target_pid; see fault.log" >&2
            return 1
        fi
        sleep 0.1
    done
}

stop_bpf() {
    if [[ ${DSA_TEST:-0} == 1 ]]; then
        if [[ -n $profile_bpf_pid ]]; then
            local signal attempt
            # bpftrace prints its final maps on SIGINT. Bound shutdown if it stalls.
            for signal in INT TERM KILL; do
                if ! kill -0 "$profile_bpf_pid" 2>/dev/null &&
                   ! kill -0 -- "-$profile_bpf_pid" 2>/dev/null; then
                    break
                fi
                printf 'Sending SIG%s to tracer group %s\n' "$signal" "$profile_bpf_pid" \
                    >>"${res_path}/fault_cleanup.txt"
                sudo kill -"$signal" -- "-$profile_bpf_pid" 2>/dev/null || true
                for ((attempt=0; attempt<30; attempt++)); do
                    if ! kill -0 "$profile_bpf_pid" 2>/dev/null &&
                       ! kill -0 -- "-$profile_bpf_pid" 2>/dev/null; then
                        break
                    fi
                    sleep 0.1
                done
            done
            if kill -0 "$profile_bpf_pid" 2>/dev/null ||
               kill -0 -- "-$profile_bpf_pid" 2>/dev/null; then
                echo "Tracer cleanup timed out for PID $profile_bpf_pid" >&2
                profile_bpf_pid=
                return 1
            fi
            local status=0
            wait "$profile_bpf_pid" 2>/dev/null || status=$?
            profile_bpf_pid=
            if ((status != 0 && status != 130)); then
                echo "Migration-entry tracer exited with status $status" >&2
                return 1
            fi
        fi
    fi
}

run_in_dir() {
    local dir="$1"
    shift
    pushd "${dir}" >/dev/null
    "$@"
    popd >/dev/null
}

wait_for_redis_ready() {
    local timeout_seconds=${REDIS_READY_TIMEOUT:-180} deadline
    [[ $timeout_seconds =~ ^[0-9]{1,6}$ ]] && ((10#$timeout_seconds > 0)) || {
        echo 'REDIS_READY_TIMEOUT must be a positive number of seconds.' >&2
        return 1
    }
    deadline=$((SECONDS + 10#$timeout_seconds))
    until [[ "$(timeout 2 redis-cli -p 15000 ping 2>/dev/null)" == "PONG" ]]; do
        if ((SECONDS >= deadline)); then
            echo "Redis did not become ready within ${timeout_seconds}s." >&2
            return 1
        fi
        echo "Waiting for Redis to load RDB..."
        sleep 1
    done
    echo "Redis is ready!"
}

start_db() {
    QPS=$REDIS_QPS
    run_in_dir "$DB_BENCH_PATH" bash start_redis_preload.sh
    wait_for_redis_ready
    sudo python3 "$PROFILE_SCRIPT_DIR/owned_redis.py" record "$res_path" --policy "$CONFIG"
    redis-cli -p 15000 DBSIZE > "$res_path/redis_key_count.txt"
    [[ $(<"$res_path/redis_key_count.txt") -ge 6000000 ]] || { echo 'Incomplete Redis preload' >&2; return 1; }
    record_interrupt_loaded 0
    if [[ ${CMD_AE_TRACE_FAULTS:-1} == 1 ]]; then start_bpf; fi
    verify_dsa_settings
    run_in_dir "$DB_BENCH_PATH" bash query_redis.sh "$WORKLOAD" "$CONFIG" "$config_name" "$QPS"
    if [[ ${CMD_AE_TRACE_FAULTS:-1} == 1 ]]; then
        kill -0 "$profile_bpf_pid" 2>/dev/null || { echo 'Migration-entry trace ended during query' >&2; return 1; }
        stop_bpf
        grep -Fq 'Latency histograms (us):' "$res_path/fault.log" || { echo 'Missing END of migration-entry trace' >&2; return 1; }
    fi
}

move_db_logs() {
    local src_base="${PATH_TO_RESULT%/}/${BENCH}_${CONFIG}_${config_name}"
    mv "${src_base}/workload${WORKLOAD}_qps${QPS}_Run_0.log" "${res_path}"
    mv "${src_base}/workload${WORKLOAD}_qps${QPS}_Run_0.raw.log" "${res_path}"
    #mv "${src_base}/workload${WORKLOAD}_Run_0.log" "${res_path}"
    #mv "${src_base}/workload${WORKLOAD}_Run_0.raw.log" "${res_path}"


    echo "sleep 5"
    sleep 5
    #python3 ycsb_latency_stats.py \
    #    "${res_path}/workload${WORKLOAD}_qps${QPS}_Run_0.raw.log" \
    #    20 0.5 0.5 >"${res_path}/parsed.log"
}

finish_dsa_profile() {
    local status=$? file src_base cleanup_status=0
    trap - EXIT INT TERM
    set +e
    stop_bpf || cleanup_status=$?
    if ((status == 0)); then
        status=$cleanup_status
    fi
    if [[ ! -f ${res_path}/migrate_copy_after.txt ]]; then
        capture_stat_snapshot after
    fi
    # Keep diagnostics even when preload, the query, or log parsing fails.
    sudo dmesg --color=never >"${res_path}/kernel_exit.log" 2>&1
    if [[ -n $QPS ]]; then
        src_base="${PATH_TO_RESULT%/}/${BENCH}_${CONFIG}_${config_name}"
        for file in "${src_base}/workload${WORKLOAD}_qps${QPS}_Run_0.log" \
                    "${src_base}/workload${WORKLOAD}_qps${QPS}_Run_0.raw.log"; do
            if [[ -f $file ]]; then
                mv -- "$file" "$res_path/"
            fi
        done
    fi
    printf '%s\n' "$status" >"${res_path}/profile_exit_status"
    exit "$status"
}

if [[ ${DSA_TEST:-0} == 1 ]]; then
    trap finish_dsa_profile EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    verify_dsa_settings
    {
        printf 'kernel=%s\npolicy=%s\nworkload=%s\niteration=%s\nqps=%s\n' \
            "$(uname -r)" "$CONFIG" "$WORKLOAD" "$ITERATION" "$REDIS_QPS"
        printf 'client_threads=8\nclient_cpus=19-30\nserver_cpu=0\n'
        record_copy_group
        printf 'copy_mode=%s\n' "${DSA_EXPECTED_MODE:-84}"
    } >"${res_path}/profile_metadata.txt"
fi

set_proc_value /proc/offload_print_level 0
set_proc_value /proc/tpm_stat 0
set_proc_value /proc/hppb_ctrl 0
set_proc_value /proc/sys/kernel/numa_balancing 0
echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null

sudo dmesg -c >/dev/null
capture_stat_snapshot "before"

start_db
sleep 5
capture_stat_snapshot "after"
verify_dsa_settings

echo "Dump migration statistics"
cat /proc/tpm_stat
sudo dmesg -c >"${res_path}/log_time.txt"

echo "Dump migration timing frame"
cat /proc/hppb_ctrl
sudo dmesg -c >>"${res_path}/log_time.txt"

python3 parse_log.py "${res_path}/log_time"
move_db_logs
if [[ ${DSA_TEST:-0} == 1 && $BENCH == redis ]]; then
    # Preserve the final placement/counters before freeing the server's pages.
    # Failed profiles retain Redis; successful ones require a confirmed drain.
    sudo python3 "$PROFILE_SCRIPT_DIR/owned_redis.py" stop "$res_path" --policy "$CONFIG" \
        --mode "${DSA_EXPECTED_MODE:-84}" --batch-size "${DSA_EXPECTED_BATCH:-512}" --device "${DSA_DEVICE:-dsa0}"
fi
