#!/usr/bin/env bash
set -euo pipefail
ae=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
lib=$ae/software/cmdc
backend= batch=64 action=--plan
reset=()
usage() {
    echo 'system.sh --backend ucr-dsa|type2 [--batch 64|256|512] [--plan|--inspect|--apply] [--shared-reset-confirmed]'
}
while (($#)); do
    case $1 in
        --backend) backend=${2:?}; shift 2 ;;
        --batch) batch=${2:?}; shift 2 ;;
        --plan|--apply|--inspect) action=$1; shift ;;
        --shared-reset-confirmed) reset=(--shared-reset-confirmed); shift ;;
        -h|--help) usage; exit ;;
        *) usage >&2; exit 2 ;;
    esac
done
case $backend in ucr-dsa) mode=4 ;; type2) mode=82 ;; *) usage >&2; exit 2 ;; esac
case $batch in 64|256|512) ;; *) usage >&2; exit 2 ;; esac
args=(--mode "$mode" --batch-size "$batch" --kernel-tree "$lib")
# Apply platform tuning for Type2.
# Both backends lock the CPUFreq policy limits to 2000 MHz.
if [[ $mode == 82 ]]; then args+=(--platform-tuning); fi
if [[ $action == --plan ]]; then exec python3 "$ae/scripts/setup/cmdc/setup_m5_dsa.py" "${args[@]}" --plan; fi
source "$ae/scripts/setup/cmdc/fig11-platform.sh"
check_fig11_platform
if [[ $action == --inspect ]]; then action=--dry-run; fi
exec python3 "$ae/scripts/setup/cmdc/setup_m5_dsa.py" "${args[@]}" "$action" "${reset[@]}"
