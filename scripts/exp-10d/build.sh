#!/usr/bin/env bash
# Build the 10d helpers only. This does not load modules or touch FPGA state.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$here/../.."
kernel=6.11.0-mig-offload-no-dbg-snc-type2-ab
kdir=${KDIR:-/lib/modules/$kernel/build}
if [[ ! -s $kdir/Module.symvers || ! -f $kdir/include/config/kernel.release ||
      $(<"$kdir/include/config/kernel.release") != "$kernel" ]]; then
    echo "Set KDIR to the prepared tree for $kernel" >&2
    exit 1
fi
test -x software/pcm/pcm-memory-daemon
(cd software; sha256sum --check --quiet "$here/pcm.sha256")
lib=software/cmdc/gups
out=build/exp-10d
mkdir -p "$out"
work=$(mktemp -d "$out/.build.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
cp "$lib"/kmods/kmod_batch_mig/{page_migrate.c,Makefile} "$work/"
make -C "$work" -j"$(nproc)" KDIR="$kdir" LOCALVERSION=
[[ $(modinfo -F vermagic "$work/page_migrate.ko") == "$kernel "* ]]
cmake -S "$lib/m5_manager_userspace" -B "$work/manager" -DCMAKE_BUILD_TYPE=Release
cmake --build "$work/manager" --parallel "$(nproc)"
gcc -std=gnu11 -O3 -msse4 -g -march=native -funroll-loops -DWORKLOAD_READ -DCHUNK_SIZE=64 -DCL_PER_CHUNK=1 \
    "$lib/gups-opt.c" -o "$work/gups64-r" -lpthread -lnuma
install -m 0644 "$work/page_migrate.ko" "$out/"
install -m 0755 "$work/manager/m5_manager" "$work/gups64-r" "$out/"
sha256sum "$out"/{gups64-r,m5_manager,page_migrate.ko} > "$work/binaries.sha256"
mv "$work/binaries.sha256" "$out/"
sha256sum -c "$out/binaries.sha256"
