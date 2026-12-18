#!/usr/bin/env bash
# Configure the kernel DSA migration backend on SPR4.
# Configure the copy queue without starting a workload or migration policy.
set -euo pipefail
shopt -s nullglob

apply=0
device=dsa0
chunk_pages=16
wq_size=128
batch_size=32
offload_mode=84
debug_copy=0
max_batch_size=0
kernel_tree=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../software/cmdc" && pwd)
sysfs=/sys/bus/dsa/devices
reuse_queue=

usage()
{
    cat <<'EOF'
Usage: bash scripts/setup/cmdc/setup_dsa.sh [options]

Default: read-only preflight and dry run. Add --apply to load the provider,
configure an unused dedicated kernel queue, and select DSA migration copying.
Run setup before starting migration workloads or policies.

Options:
  --apply              Apply setup (requires root).
  --dry-run            Preflight and print the plan without changing the host.
  --device dsaN        DSA device (default dsa0).
  --chunk-pages N      Module completion chunk, 1..128 (default 16).
  --wq-size N          Queue entries (default 128; exact size when reusing).
  --batch-size N       Migration batch, 32..512 in steps of 32 (default 32).
  --mode 4|84          DSA baseline or optimized path (default 84).
  --max-batch-size N   Hardware BATCH limit (power of two); mode 4 defaults
                       to 512 for the full sweep, mode 84 uses the chunk size.
  --debug-copy         Add CPU copy verification (mode 12 or 92).
  --kernel-tree PATH   Tree containing tools/dsa/setup-migration.sh
                       (default bundled helper).
  -h, --help           Show this help.

Examples (also work from fish):
  bash scripts/setup/cmdc/setup_dsa.sh --batch-size 128
  sudo bash scripts/setup/cmdc/setup_dsa.sh --batch-size 128 --apply
  sudo bash scripts/setup/cmdc/setup_dsa.sh --batch-size 32 --debug-copy --apply

An enabled compatible migrate queue is reused without reconfiguration.
Conflicting or partially configured resources require manual inspection;
this script never disables queues, unloads modules, or resets devices.
Settings apply to this boot only. This script does not start a test.
EOF
}

die() { printf 'setup_dsa: %s\n' "$*" >&2; exit 1; }

read_attr()
{
    local value
    [[ -r $1 ]] || die "cannot read $1"
    value=$(cat -- "$1")
    printf '%s' "$value"
}

positive_number()
{
    [[ $2 =~ ^[0-9]{1,6}$ ]] || die "$1 requires a positive integer"
    ((10#$2 > 0)) || die "$1 must be positive"
}

show_command()
{
    printf '  '
    printf '%q ' "$@"
    printf '\n'
}

while (($#)); do
    case $1 in
        --apply) apply=1; shift ;;
        --dry-run) apply=0; shift ;;
        --debug-copy) debug_copy=1; shift ;;
        --device|--kernel-tree|--chunk-pages|--wq-size|--batch-size|--mode|--max-batch-size)
            (($# >= 2)) || die "$1 needs a value"
            case $1 in
                --device) device=$2 ;;
                --kernel-tree) kernel_tree=$2 ;;
                --mode)
                    [[ $2 == 4 || $2 == 84 ]] || die "--mode must be 4 or 84"
                    offload_mode=$2
                    ;;
                *)
                    positive_number "$1" "$2"
                    case $1 in
                        --chunk-pages) chunk_pages=$((10#$2)) ;;
                        --wq-size) wq_size=$((10#$2)) ;;
                        --batch-size) batch_size=$((10#$2)) ;;
                        --max-batch-size) max_batch_size=$((10#$2)) ;;
                    esac
                    ;;
            esac
            shift 2
            ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
done

[[ $device =~ ^dsa[0-9]+$ ]] || die "invalid DSA device: $device"
((chunk_pages <= 128)) || die "--chunk-pages must be in 1..128"
((batch_size >= 32 && batch_size <= 512 && batch_size % 32 == 0)) ||
    die "--batch-size must be 32..512 in steps of 32"
minimum_size=$(((512 + chunk_pages - 1) / chunk_pages))
minimum_batch=$chunk_pages
((minimum_batch >= 2)) || minimum_batch=2
if ((offload_mode == 4)); then
    ((max_batch_size)) || max_batch_size=512
    ((max_batch_size >= batch_size)) || die "mode 4 needs a hardware BATCH limit >= outer batch"
fi
if ((max_batch_size)); then
    (( (max_batch_size & (max_batch_size - 1)) == 0 )) || die "--max-batch-size must be a power of two"
    ((max_batch_size >= minimum_batch)) || die "--max-batch-size is smaller than the optimized chunk"
    minimum_batch=$max_batch_size
fi
((!debug_copy)) || offload_mode=$((offload_mode | 8))
((wq_size >= minimum_size)) ||
    die "--wq-size must be at least $minimum_size for a 512-page request"
((!apply || EUID == 0)) || die "use sudo bash scripts/setup/cmdc/setup_dsa.sh ... --apply"

for command in bash cat readlink uname getconf modprobe modinfo accel-config; do
    command -v "$command" >/dev/null || die "missing command: $command"
done
helper=$kernel_tree/tools/dsa/setup-migration.sh
[[ -r $helper ]] || die "missing queue helper: $helper (use --kernel-tree)"
if ((max_batch_size)); then
    [[ $(bash "$helper" --help) == *--max-batch-size* ]] || die "kernel queue helper lacks --max-batch-size; use the baseline kernel tree"
fi
[[ $(getconf PAGESIZE) == 4096 ]] || die "this setup expects 4 KB base pages"
for node in 0 1 2; do
    [[ -d /sys/devices/system/node/node$node ]] ||
        die "expected SPR4 NUMA node $node is missing"
done
for control in cxl_migrate_mode cxl_offload_mode offload_migrate_batch_size migrate_copy_stats; do
    [[ -r /proc/$control ]] || die "missing /proc/$control; boot the DSA migration kernel"
done
if ((apply)); then
    for control in cxl_migrate_mode cxl_offload_mode offload_migrate_batch_size; do
        [[ -w /proc/$control ]] || die "/proc/$control is not writable"
    done
fi

release=$(uname -r)
chunk_param=/sys/module/idxd_migrate/parameters/chunk_pages
if [[ -e $chunk_param ]]; then
    [[ $(read_attr "$chunk_param") == "$chunk_pages" ]] ||
        die "idxd_migrate is already loaded with chunk_pages=$(read_attr "$chunk_param"); requested $chunk_pages. No module is unloaded automatically."
else
    vermagic=$(modinfo -F vermagic idxd_migrate) ||
        die "idxd_migrate is not installed for $release"
    [[ ${vermagic%% *} == "$release" ]] || die "idxd_migrate vermagic does not match $release"
fi

printf 'Kernel: %s\nDSA: %s; chunk: %s pages; queue: %s entries\n' \
    "$release" "$device" "$chunk_pages" "$wq_size"
printf 'Requested migration settings: cxl_migrate_mode=1, cxl_offload_mode=%s, batch=%s\n' \
    "$offload_mode" "$batch_size"
printf 'Current migration settings: cxl_migrate_mode=%s, cxl_offload_mode=%s, batch=%s\n' \
    "$(read_attr /proc/cxl_migrate_mode)" "$(read_attr /proc/cxl_offload_mode)" \
    "$(read_attr /proc/offload_migrate_batch_size)"

# Refuse to silently reuse a different experiment configuration. An existing
# queue may have larger transfer/batch limits, but the requested queue size is
# exact so repeated runs preserve the chosen resource budget.
validate_queue()
{
    local queue=$1 attr expected group engine engines=0
    [[ $(read_attr "$sysfs/$device/state") == enabled ]] || die "$device is not enabled"
    for attr in state type mode driver_name size block_on_fault; do
        case $attr in
            state) expected=enabled ;;
            type) expected=kernel ;;
            mode) expected=dedicated ;;
            driver_name) expected=migrate ;;
            size) expected=$wq_size ;;
            block_on_fault) expected=0 ;;
        esac
        [[ $(read_attr "$queue/$attr") == "$expected" ]] ||
            die "${queue##*/}: $attr must be $expected; existing queue left unchanged"
    done
    [[ $(readlink -f "$queue/driver") == /sys/bus/dsa/drivers/migrate ]] ||
        die "${queue##*/} is not bound to the migrate driver"
    (( $(read_attr "$queue/max_transfer_size") >= 4096 )) || die "queue transfer limit is below 4096"
    (( $(read_attr "$queue/max_batch_size") >= minimum_batch )) || die "queue batch limit is below $minimum_batch"
    group=$(read_attr "$queue/group_id")
    [[ $group =~ ^[0-9]+$ && -d $sysfs/group${device#dsa}.$group ]] || die "queue has no valid group"
    for engine in "$sysfs"/engine"${device#dsa}".*; do
        if [[ $(read_attr "$engine/group_id") == "$group" ]]; then
            engines=$((engines + 1))
        fi
    done
    ((engines > 0)) || die "queue group has no assigned engine"
    printf 'Verified %s: group=%s, engines=%s, NUMA=%s\n' "${queue##*/}" \
        "$group" "$engines" "$(read_attr "$sysfs/$device/numa_node")"
}

find_existing_queue()
{
    local queue
    reuse_queue=
    for queue in "$sysfs"/wq"${device#dsa}".*; do
        if [[ $(read_attr "$queue/driver_name") == migrate ||
              $(read_attr "$queue/name") == "migrate-$device" ]]; then
            [[ -z $reuse_queue ]] || die "multiple migrate queues on $device; inspect manually"
            validate_queue "$queue"
            reuse_queue=$queue
        fi
    done
}

queue_args=(--device "$device" --chunk-pages "$chunk_pages" --wq-size "$wq_size")
((!max_batch_size)) || queue_args+=(--max-batch-size "$max_batch_size")
if [[ ! -d $sysfs/$device ]]; then
    show_command modprobe idxd
    if ((apply)); then
        modprobe idxd
        [[ -d $sysfs/$device ]] || die "$device was not discovered after loading idxd"
    else
        printf 'Device is not visible yet; queue-resource validation is deferred until idxd is loaded.\n'
    fi
fi
if [[ -d $sysfs/$device ]]; then
    find_existing_queue
    if [[ -z $reuse_queue ]]; then
        # Validate resource availability before loading the provider or writing
        # any migration controls. The kernel helper defaults to a dry run.
        printf 'Queue resource preflight (preview only; --apply loads the provider before enabling):\n'
        bash "$helper" "${queue_args[@]}"
    fi
fi

if [[ ! -e $chunk_param ]]; then
    show_command modprobe idxd_migrate "chunk_pages=$chunk_pages"
    if ((apply)); then
        modprobe idxd_migrate "chunk_pages=$chunk_pages"
    fi
fi
if [[ -z $reuse_queue ]]; then
    show_command bash "$helper" "${queue_args[@]}" --apply
    if ((apply)); then
        # The helper rechecks resources and the loaded chunk parameter.
        bash "$helper" "${queue_args[@]}" --apply
    fi
else
    printf 'Reusing %s without changing its configuration.\n' "${reuse_queue##*/}"
fi

if ((apply)); then
    [[ $(read_attr "$chunk_param") == "$chunk_pages" ]] || die "loaded chunk size mismatch"
    find_existing_queue
    [[ -n $reuse_queue ]] || die "no enabled migrate queue after setup"
fi

set_control()
{
    local path=$1 value=$2
    printf '  echo %q > %q\n' "$value" "$path"
    if ((apply)); then
        printf '%s\n' "$value" > "$path"
        [[ $(read_attr "$path") == "$value" ]] || die "readback mismatch for $path"
    fi
}

# Select DSA last, after verifying the queue and other migration controls.
set_control /proc/offload_migrate_batch_size "$batch_size"
set_control /proc/cxl_migrate_mode 1
set_control /proc/cxl_offload_mode "$offload_mode"

if ((apply)); then
    printf '\nDSA queue and migration selectors are configured. No workload was started.\n'
else
    printf '\nDry run complete: no modules loaded, queues configured, or controls written.\n'
fi
printf 'Current cumulative copy counters (not evidence of a new test):\n'
cat /proc/migrate_copy_stats
printf '\nIntegration notes:\n'
missing=()
for interface in pfn_shm cxl_migrate_pfn_cnt cxl_migrate_node cxl_migrate_batch; do
    [[ -e /proc/$interface ]] || missing+=("/proc/$interface")
done
if ((${#missing[@]})); then
    printf '  static_m5 helper interfaces missing: %s\n' "${missing[*]}"
    printf '  Prepare/load the matching page_migrate helper separately for static_m5.\n'
else
    printf '  static_m5 submission interfaces are present; tracker/policy setup remains separate.\n'
fi
