#!/usr/bin/env bash
# Build the plugin, tests, offline reference, capture worker and production
# executable without opening FPGA devices. All output goes into the build tree.
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
d=$src/device
lib=$src/../cmdp
out=$(realpath "$1")
mkdir -p "$out"
clang++-14 --version > "$out/versions.txt"
g++ --version >> "$out/versions.txt"
opt-14 --version >> "$out/versions.txt"
cmake -S "$src" -B "$out/plugin" -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR="$(llvm-config-14 --cmakedir)"
cmake --build "$out/plugin" -j 8
ctest --test-dir "$out/plugin" -j3 --output-on-failure | tee "$out/regressions.log"
grep -q '100% tests passed, 0 tests failed out of 3' "$out/regressions.log"
! grep -q 'Skipped' "$out/regressions.log" || exit 1
flags=(-O3 -DNDEBUG -std=gnu++17 -march=native -fPIC -fopenmp -pthread
       -I"$src/include" -I"$lib" -I"$lib/apps" -I"$lib/apps/merci_perf_eval")
cc -O2 -Wall -Wextra -Werror -fPIC -c "$lib/flush.c" -o "$out/flush.o"
cc -shared "$out/flush.o" -o "$out/libcmdp_flush.so"
g++ "${flags[@]}" -c "$d/worker.cpp" -o "$out/worker.o"
g++ "${flags[@]}" -DCMDP_CAPTURE -DCMDP_REFERENCE "$d/apps.cpp" -lnuma -o "$out/reference"
for mode in device capture; do
    bash "$d/compile.sh" "$out/plugin/CmdPPass.so" "$d/kernels.cpp" "$out/$mode" "$mode"
    for region in hnsw.data_level0_memory merci.embedding_table; do
        grep -Fqx "Region $region: ACCEPTED" "$out/$mode.proof"
    done
    test "$(grep -c 'device: fid16-256B' "$out/$mode.proof")" = 2
    test "$(grep -c 'device: va8-lines' "$out/$mode.proof")" = 2
    grep -Fqx '    hint_size: 9' "$out/$mode.proof"
    grep -Fqx '    hint_size: 17' "$out/$mode.proof"
    if [[ $mode == device ]]; then
        test "$(grep -c -w vmovntdq "$out/device.asm")" = 4
        test "$(grep -c -w sfence "$out/device.asm")" = 2
        test "$(grep -c -w callq "$out/device.asm")" = 12
        for call in device_acquire phase_begin phase_end device_release; do
            test "$(grep -c "cmdp_$call" "$out/device.asm")" = 3
        done
        grep -qw prefetcht0 "$out/device.asm"
        extra=("$lib/apps/packet.cpp" "$lib/cmdp_hw.cpp" "$out/flush.o")
    else
        extra=(-DCMDP_CAPTURE)
    fi
    g++ "${flags[@]}" "$d/apps.cpp" "$out/$mode.o" "$out/worker.o" "${extra[@]}" -lnuma -o "$out/$mode"
done
cmp "$out/capture.bc" "$out/device.bc"
echo 'PASS both HNSW vector sizes, both MERCI hint sites and inline device stores'
