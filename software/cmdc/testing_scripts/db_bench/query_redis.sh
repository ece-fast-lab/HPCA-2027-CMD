#!/usr/bin/env bash
set -x
REDIS_SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)
M5_PROFILE="$REDIS_SCRIPT_DIR/../test_page_mig/manager_profile.py"

set -e
set +m
source "${REDIS_SCRIPT_DIR}/../../config/env.sh"
source "${REDIS_SCRIPT_DIR}/func_redis_ycsb.sh"
QUERY_PID=''
MANAGER_PID=''
MANAGER_DRAIN_UNCONFIRMED=0

stop_m5_manager() {
    local attempt status=0
    [[ -n $MANAGER_PID ]] || return 0
    ((MANAGER_DRAIN_UNCONFIRMED == 0)) || return 124
    # The fixed manager drains its worker and disables tracker rates on TERM.
    # Do not immediately kill the entire group while graceful cleanup runs.
    kill -TERM "$MANAGER_PID" 2>/dev/null || true
    for ((attempt=0; attempt<150; attempt++)); do
        kill -0 "$MANAGER_PID" 2>/dev/null || break
        sleep 0.1
    done
    if kill -0 "$MANAGER_PID" 2>/dev/null; then
        echo 'm5_manager drain unconfirmed after 15 seconds; retaining manager and Redis; stopping this run.' >&2
        MANAGER_DRAIN_UNCONFIRMED=1
        printf '124\n' > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_exit_status"
        printf 'pid=%s\ndrain_confirmed=0\nforced_kill=0\n' "$MANAGER_PID" \
            > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_shutdown_unconfirmed.txt"
        return 124
    fi
    wait "$MANAGER_PID" || status=$?
    MANAGER_PID=''
    printf '%s\n' "$status" > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_exit_status"
    ((status == 0))
}

start_m5_manager() {
    local -a launch=(setsid --wait)
    [[ $EUID == 0 ]] || launch+=(sudo)
    local manager_command
    manager_command=$(python3 -B "$M5_PROFILE" command)
    mapfile -t -O "${#launch[@]}" launch <<< "$manager_command"
    printf '%q ' "${launch[@]}" > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_command.txt"
    printf '\n' >> "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_command.txt"
    "${launch[@]}" > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager.log" 2>&1 &
    MANAGER_PID=$!
    printf '%s\n' "$MANAGER_PID" > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_pid"
}

wait_for_query_and_manager() {
    local finished status=0
    if [[ -z $MANAGER_PID ]]; then
        wait "$QUERY_PID" || status=$?
        QUERY_PID=''
        return "$status"
    fi
    # Bash 5.1+ identifies which direct child terminated. Any manager exit
    # before YCSB completes invalidates the experiment, including exit zero.
    wait -n -p finished "$QUERY_PID" "$MANAGER_PID" || status=$?
    if [[ ${finished:-} == "$MANAGER_PID" ]]; then
        printf '%s\n' "$status" > "${PROFILE_RESULT_DIR:-$RESULT_PATH}/manager_exit_status"
        MANAGER_PID=''
        echo "m5_manager exited during YCSB (status $status)." >&2
        return 1
    fi
    if [[ ${finished:-} != "$QUERY_PID" ]]; then
        echo 'Could not supervise the Redis query and m5_manager.' >&2
        return 1
    fi
    QUERY_PID=''
    return "$status"
}

cleanup_redis_query() {
    local status=$? cleanup_status=0
    trap - EXIT INT TERM
    set +e
    if [[ -n $QUERY_PID ]]; then
        # The query subshell traps TERM, kills its own YCSB groups, and reaps
        # its children before this wait returns.
        kill -TERM "$QUERY_PID" 2>/dev/null
        wait "$QUERY_PID" 2>/dev/null
    fi
    if [[ -n $MANAGER_PID ]]; then
        stop_m5_manager || cleanup_status=$?
    fi
    [[ $status != 0 ]] || status=$cleanup_status
    exit "$status"
}
trap cleanup_redis_query EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

verify_dsa_settings() {
    [[ ${DSA_TEST:-0} == 1 ]] || return 0
    if [[ $(cat /proc/cxl_migrate_mode) != 1 ||
          $(cat /proc/cxl_offload_mode) != "${DSA_EXPECTED_MODE:-84}" ||
          $(cat /proc/offload_migrate_batch_size) != "${DSA_EXPECTED_BATCH:-512}" ]]; then
        echo 'DSA migration selectors changed before policy startup.' >&2
        return 1
    fi
    if [[ ${DSA_EXPECTED_MODE:-84} == 4 || ${DSA_EXPECTED_MODE:-84} == 84 ]]; then
        [[ $(cat /sys/module/idxd_migrate/parameters/chunk_pages) == "${DSA_EXPECTED_CHUNK:-16}" ]] || return 1
    fi
}

require_idle_damon() {
    # Include in-kernel DAMON modules: damo start would otherwise offer to
    # disable someone else's monitor. Read debugfs globs with root access.
    sudo bash -c '
        for state in /sys/kernel/mm/damon/admin/kdamonds/*/state \
                     /sys/kernel/debug/damon/monitor_on \
                     /sys/kernel/debug/damon/monitor_on_DEPRECATED \
                     /sys/kernel/debug/damon/*/monitor_on \
                     /sys/module/damon_*/parameters/enabled \
                     /sys/module/damon_*/parameters/enable; do
            [[ -f "$state" ]] || continue
            value=$(cat "$state") || exit 1
            case "$value" in
                on|Y|y|1)
                    echo "Refusing to replace preexisting DAMON: $state" >&2
                    exit 1
                    ;;
            esac
        done
    '
}

sudo bash "${REDIS_SCRIPT_DIR}/../../config/core_pqos/set_1t_llc.sh"

WORKLOAD=${1:-a}
config=${2:-$time_tag}
setup=${3:-$time_tag}
target_qps=${4:?}

echo "testing with ${config}, ${setup}"
RESULT_PATH="$PATH_TO_RESULT/redis_${config}_${setup}"
mkdir -p "${PROFILE_RESULT_DIR:-$RESULT_PATH}"
if [[ $config == static_m5 || $config == m5 ]]; then
    ((BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1))) || {
        echo 'Manager supervision requires Bash 5.1 or later.' >&2
        exit 1
    }
fi
if [[ $config == static_m5 && ${DSA_TEST:-0} == 1 ]]; then
    require_idle_damon
    sudo python3 "$REDIS_SCRIPT_DIR/../test_page_mig/check_static_m5.py" --require-idle \
        --mode "${DSA_EXPECTED_MODE:-84}" --batch-size "${DSA_EXPECTED_BATCH:-512}" --device "${DSA_DEVICE:-dsa0}" \
        > "${PROFILE_RESULT_DIR}/static_m5_query_preflight.json"
fi

verify_dsa_settings
set_cgroup_cfg "0,${CXL_NODE}" 100G
query_redis "workload${WORKLOAD}" "${target_qps}" &
QUERY_PID=$!

echo "Ten-second query warmup"
sleep 10

# A failed/finished warmup must not start a migration policy afterward.
if ! kill -0 "$QUERY_PID" 2>/dev/null; then
    wait "$QUERY_PID"
    QUERY_PID=''
    exit 0
fi
verify_dsa_settings

set_cgroup_cfg "0,${CXL_NODE}" 100G
if [[ ${DSA_TEST:-0} == 1 ]]; then
    sudo python3 "$REDIS_SCRIPT_DIR/../test_page_mig/check_static_m5.py" --require-idle \
        --mode "${DSA_EXPECTED_MODE:-84}" --batch-size "${DSA_EXPECTED_BATCH:-512}" --device "${DSA_DEVICE:-dsa0}" \
        > "${PROFILE_RESULT_DIR}/static_m5_manager_preflight.json"
fi
start_m5_manager
python3 -B "$M5_PROFILE" check "$MANAGER_PID" "${PROFILE_RESULT_DIR:-$RESULT_PATH}"
wait_for_query_and_manager
