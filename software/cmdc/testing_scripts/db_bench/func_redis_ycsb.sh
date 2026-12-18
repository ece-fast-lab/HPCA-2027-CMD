INSTANCE=1
THREADS=8
TARGET=40000
#TARGET=40000
REDIS_PORT_START=15000

#RESULT_PATH="${YCSB_PATH}/redis_eac/${NODE_CONFIG}"
CGROUP_PATH=/sys/fs/cgroup/app
WORKLOAD_PATH="${YCSB_DATA:?Source software/cmdc/config/env.sh first}/workloads"

YCSB_CORES="19-30"

[[ -d $CGROUP_PATH ]] || sudo cgconfigparser -l "$(dirname -- "${BASH_SOURCE[0]}")/../../config/cgconfig.conf" || return $?

# cgconfigparser creates the group; validate its controls before any writes.
validate_redis_cgroup() {
    local control
    for control in cpuset.cpus cpuset.mems cpuset.mems.effective memory.high memory.max; do
        if [[ ! -f "${CGROUP_PATH}/${control}" ]]; then
            echo "Missing cgroup control: ${CGROUP_PATH}/${control}" >&2
            return 1
        fi
    done
}
validate_redis_cgroup || return $?

# Each owned job runs in a separate session, so cleanup reaches its children.
stop_redis_job_group() {
    local pid=$1 attempt
    local -a signal_cmd=(kill)
    [[ ${2:-} != sudo ]] || signal_cmd=(sudo kill)
    "${signal_cmd[@]}" -TERM -- "-$pid" 2>/dev/null || true
    for ((attempt = 0; attempt < 20; attempt++)); do
        "${signal_cmd[@]}" -0 -- "-$pid" 2>/dev/null || break
        sleep 0.1
    done
    "${signal_cmd[@]}" -KILL -- "-$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
}

redis_ycsb_cleanup() {
    local status=$? pid
    trap - EXIT INT TERM
    for pid in "${REDIS_YCSB_PIDS[@]}"; do
        [[ -z $pid ]] || stop_redis_job_group "$pid"
    done
    exit "$status"
}

redis_ycsb_begin() {
    REDIS_YCSB_PIDS=()
    # Keep setsid's PID equal to the spawned session leader, even if sourced
    # from a shell with job control enabled.
    set +m
    trap redis_ycsb_cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    command -v setsid >/dev/null || return $?
}

redis_ycsb_wait() {
    local index status
    for index in "${!REDIS_YCSB_PIDS[@]}"; do
        if wait "${REDIS_YCSB_PIDS[index]}"; then
            REDIS_YCSB_PIDS[index]=''
        else
            status=$?
            return "$status"
        fi
    done
}

# arg0: mem_node
# arg1: mem_size
set_cgroup_cfg() {
    validate_redis_cgroup || return $?
    echo "Setting cgroup to node:$1, size:$2"
    sudo sh -c "echo 0 > ${CGROUP_PATH}/cpuset.cpus"
    sudo sh -c "echo $1 > ${CGROUP_PATH}/cpuset.mems"
    sudo sh -c "echo max > ${CGROUP_PATH}/memory.high"
    sudo sh -c "echo $2 > ${CGROUP_PATH}/memory.max"
    cat ${CGROUP_PATH}/cpuset.cpus
    cat ${CGROUP_PATH}/cpuset.mems
    cat ${CGROUP_PATH}/cpuset.mems.effective
    cat ${CGROUP_PATH}/memory.high
    cat ${CGROUP_PATH}/memory.max
}

query_redis() {
    if [[ $BASHPID == $$ ]]; then
        ( query_redis "$@" )
        return $?
    fi
    set -e
    redis_ycsb_begin
    echo "run run"
    cd "${YCSB_PATH}"
    WORKLOAD=$1
    target_qps=$2
    mkdir -p "$RESULT_PATH"

    for ((j = 0; j < INSTANCE; j++)); do
        port=$((REDIS_PORT_START + j))
        echo "running redis at port ${port}"
        setsid numactl --membind="${YCSB_NODE}" -C "${YCSB_CORES}" ./bin/ycsb.sh run redis -s -P "$WORKLOAD_PATH/$WORKLOAD" \
            -p "redis.host=127.0.0.1" -p "redis.port=${port}" \
            -p "measurementtype=raw" \
            -p "measurement.raw.output_file=$RESULT_PATH/${WORKLOAD}_qps${target_qps}_Run_${j}.raw.log" \
            -threads "$THREADS" -target "$target_qps" >"$RESULT_PATH/${WORKLOAD}_qps${target_qps}_Run_${j}.log" &
        REDIS_YCSB_PIDS+=("$!")
        echo "[DEBUG] YCSB child pid is $!"
    done
    redis_ycsb_wait || exit $?
    sudo numastat -c redis-server >>"$RESULT_PATH/${WORKLOAD}_qps${target_qps}_Run_0.log"
    sleep 5
}

