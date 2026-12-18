#!/usr/bin/env bash
# Local build only. Never load a module or access the FPGA here.
set -euo pipefail
ae=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
src=$ae/software/cmdp
out=$ae/build/cmdp
case "${1-}" in
    ""|--modules|--rebuild-modules) ;;
    *) echo "usage: build-cmdp.sh [--modules|--rebuild-modules]" >&2; exit 2;;
esac
make --no-print-directory -C "$src" OUT="$out" test
if [[ ${1-} == --modules && $(uname -r) == 6.11.0-mig-offload-no-dbg-snc-type2-ab ]]; then
    exec python3 -B "$ae/scripts/setup/common/stage-helpers.py" cmdp
fi
if [[ ${1-} == --modules || ${1-} == --rebuild-modules ]]; then
    kdir=${KDIR:-/lib/modules/$(uname -r)/build}
    [[ -s $kdir/Module.symvers ]] || { echo "Missing prepared kernel build at $kdir" >&2; exit 1; }
    dest=$out/kmod/$(uname -r)
    mkdir -p "$dest"
    cp -p "$src"/kmod/{Makefile,arena.h,buff_test.c,cmdp_local.c} "$dest/"
    make --no-print-directory -C "$kdir" M="$dest" LOCALVERSION= -j2 modules
    for module in cmdp_local buff_test; do
        [[ $(modinfo -F vermagic "$dest/$module.ko") == "$(uname -r) "* ]] ||
            { echo "Kernel release mismatch for $module" >&2; exit 1; }
    done
fi
