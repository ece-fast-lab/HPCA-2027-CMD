# Database paths and CPU settings for a live SPR4 profile.
set -e
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ae=$(cd -- "$SCRIPT_DIR/../../.." && pwd)
M5_PATH="$ae/build/cmdc"
YCSB_PATH="$ae/software/ycsb"
YCSB_DATA="$ae/assets/ycsb"
BPF_SCRIPT_DIR="$ae/software/cmdc/testing_scripts/bpftrace_script"
PATH_TO_RESULT="${PROFILE_RESULT_DIR:?}/staging"
CXL_NODE=2
YCSB_NODE=1
time_tag=$(date -u +%Y%m%dT%H%M%SZ)
if [[ -f /sys/devices/system/cpu/intel_pstate/no_turbo ]]; then
    echo 1 > /sys/devices/system/cpu/intel_pstate/no_turbo
else
    for path in /sys/devices/system/cpu/cpu[0-9]*; do
        [[ ! -e $path/online || $(<"$path/online") == 1 ]] || continue
        cpu=${path##*cpu}
        value=$(rdmsr -p "$cpu" 0x1a0)
        wrmsr -p "$cpu" 0x1a0 "$((16#$value | 1 << 38))"
    done
fi
python3 "$ae/scripts/setup/cmdc/cpu_frequency.py" --apply
wrmsr -a 0x620 0x1919
echo 3 > /proc/sys/vm/drop_caches
