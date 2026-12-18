#!/usr/bin/env bash
set -euo pipefail
dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "$dir/../../config/env.sh"
source "$dir/func_redis_ycsb.sh"
[[ -z $(<"$CGROUP_PATH/cgroup.procs") ]] || { echo 'app cgroup is occupied' >&2; exit 1; }
set_cgroup_cfg "$CXL_NODE" 100G
# Keep the archived RDB immutable and put new log/PID files in this case.
sudo cgexec -g cpuset,memory:app redis-server "$ae/software/cmdc/config/redis.conf" \
    --bind 127.0.0.1 --daemonize yes --port 15000 --dir "$YCSB_DATA" --dbfilename dump.rdb \
    --pidfile "$PROFILE_RESULT_DIR/redis.pid" --logfile "$PROFILE_RESULT_DIR/redis-server.log" \
    --save "" --appendonly no
sleep 10
