#!/usr/bin/env bash
# Stage the module for the selected ABI and build user-space helpers locally.
set -euo pipefail
ae=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
lib=$ae/software/cmdc
out=$ae/build/cmdc
mkdir -p "$out"
release=6.11.0-mig-offload-no-dbg-snc-type2-ab
case $(uname -r) in
    6.11.0-mig-offload-no-dbg-snc-cxl-node-1fe7335b4|6.11.0-mig-offload-no-dbg-snc-dsa-baseline-edabd715f) release=$(uname -r) ;;
esac
jobs=$(nproc)
case "${1:-}" in
    --rebuild-module)
        prepared=${KDIR:-$ae/build/kernel}
        [[ -s $prepared/Module.symvers && $(<"$prepared/include/config/kernel.release") == "$release" ]] || {
            echo "Need a prepared $release tree. Run bash kernel/build-kernel.sh --compile or set KDIR." >&2; exit 1;
        }
        mkdir -p "$ae/build"
        tmp=$(mktemp -d "$ae/build/kmod.XXXXXX")
        trap 'rm -rf -- "$tmp"' EXIT
        cp -- "$lib/kmods/kmod_batch_mig/"{Makefile,page_migrate.c} "$tmp/"
        make -C "$tmp" KDIR="$prepared" LOCALVERSION= -j"$jobs"
        module=$tmp/page_migrate.ko ;;
    '') relative=./kernel-helpers/$release/page_migrate.ko
        module=$ae/software/$relative
        (cd "$ae/software"; awk -v name="$relative" '$2==name' SHA256SUMS | sha256sum -c --quiet -) ;;
    *) echo 'build-helpers.sh [--rebuild-module]' >&2; exit 2 ;;
esac
read -r compiled _ < <(modinfo -F vermagic "$module")
[[ $compiled == "$release" ]] || { echo "Invalid helper vermagic $compiled" >&2; exit 1; }
install -m 0644 "$module" "$out/.page_migrate.$$.ko"
mv -- "$out/.page_migrate.$$.ko" "$out/page_migrate.ko"
mgr=$lib/m5_manager_userspace
# Reconfigure after moving the package. Generated CMake files contain absolute paths.
cmake_build=$ae/build/userspace-manager
cache="$cmake_build/CMakeCache.txt"
if [[ -f $cache ]] && ! grep -Fxq "CMAKE_HOME_DIRECTORY:INTERNAL=$mgr" "$cache"; then
    cmake_build=$(mktemp -d "$ae/build/userspace-manager.XXXXXX")
fi
cmake -S "$mgr" -B "$cmake_build" -DCMAKE_BUILD_TYPE=Release
cmake --build "$cmake_build" --parallel "$jobs"
install "$cmake_build/m5_manager" "$out/.m5_manager.$$"
mv "$out/.m5_manager.$$" "$out/m5_manager"
make -C "$lib/m5_migration_check" OUT="$out" -j"$jobs"
