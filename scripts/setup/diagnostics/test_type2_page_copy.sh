#!/usr/bin/env bash
# Exercise the FPGA pair-list engine directly on its kernel-owned scratch buffers.
set -euo pipefail
setup=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
ae=$(cd -- "$setup/../.." && pwd)
lib=$ae/software/cmdc
first=4 last=512
action=plan
reset=()
usage() {
    echo 'test_type2_page_copy.sh [--plan|--run] [--pages 4..512] [--shared-reset-confirmed]'
}
while (($#)); do
    case $1 in
        --plan|--run) action=${1#--}; shift ;;
        --pages)
            [[ ${2:-} =~ ^[1-9][0-9]{0,2}$ ]] && ((2 <= $# && $2 >= 4 && $2 <= 512)) || { usage >&2; exit 2; }
            first=$2 last=$2; shift 2 ;;
        --shared-reset-confirmed) reset=(--shared-reset-confirmed); shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
if [[ $action == plan ]]; then
    printf 'Type2 direct copy: pages=%s..%s, 4096 bytes/page, 32 pages/completion group.\n' "$first" "$last"
    echo 'Live sequence: prepare Type2 at batch 64, isolate the engine, submit CXL-to-host copies, verify CSR35 and contents, restore mode 82 on success.'
    exit 0
fi
source "$setup/cmdc/fig11-platform.sh"
check_fig11_platform
# The whole operation excludes the Figure 11 sweep. Its setup helper takes
# the same experiment and manager locks as the subsequent direct check.
exec {sweep_fd}>/run/lock/hpca2027-cmd-ae.lock
flock -n "$sweep_fd" || { echo 'Another AE operation owns the sweep lock' >&2; exit 1; }
bash "$setup/build-helpers.sh"
bash "$setup/system.sh" --backend type2 --batch 64 --apply "${reset[@]}"
exec {experiment_fd}>>/run/lock/page_mig_testing.lock
flock -n "$experiment_fd" || { echo 'Experiment lock busy' >&2; exit 1; }
exec {manager_fd}>>/run/lock/m5_manager.lock
flock -n "$manager_fd" || { echo 'Manager lock busy' >&2; exit 1; }

checker="$lib/testing_scripts/test_page_mig/check_static_m5.py"
check_config() {
    python3 "$checker" --require-idle --mode 82 --batch-size 64
}
python3 - "$setup/cmdc" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from setup_m5_dsa import check_idle, check_topology, mtrr_plan
check_idle()
check_topology()
if mtrr_plan() is not None:
    sys.exit("Missing uncachable MTRR for the Type2 hint buffer")
# alloc_contig_pages() may fall back to another node. Check the actual
# physical blocks, including the end of each kernel allocation.
block_size = int(Path('/sys/devices/system/memory/block_size_bytes').read_text(), 16)
for name, pages, node in (('hppb_cxl_buf', 1024, 2), ('hppb_host_buf', 1024, 0),
                          ('hppb_dst_addr_buf', 1, 0), ('hint_buf', 2, 2)):
    with (Path('/proc') / name).open('rb', buffering=0) as stream:
        raw = stream.read(8)
    if len(raw) != 8:
        sys.exit(f"Cannot read physical address for {name}")
    address = int.from_bytes(raw, 'little')
    for index in range(address // block_size, (address + pages * 4096 - 1) // block_size + 1):
        if not (Path(f'/sys/devices/system/node/node{node}') / f'memory{index}').exists():
            sys.exit(f"{name} is outside expected NUMA node {node}")
PY
check_config
# Keep the pair list private from the mode-82 kernel provider during raw copies.
# The baseline keeps the scratch buffers allocated after deselecting the backend.
selector=/proc/cxl_offload_mode
echo 0 > "$selector"
[[ $(<"$selector") == 0 ]] || { echo 'Could not isolate the copy engine' >&2; exit 1; }
trap 'echo "Direct copy interrupted or failed; mode 0 retained. Check the last target and CSR35 before further Type2 setup." >&2' ERR
trap 'echo "Direct copy interrupted; inspect completion before further Type2 setup." >&2; exit 130' INT
trap 'echo "Direct copy interrupted; inspect completion before further Type2 setup." >&2; exit 143' TERM
"$ae/build/cmdc/type2_page_copy" "$first" "$last"
trap - ERR INT TERM
echo 82 > "$selector"
check_config
printf 'PASS Type2 direct copy for %s batch size(s), mode 82 restored.\n' "$((last - first + 1))"
