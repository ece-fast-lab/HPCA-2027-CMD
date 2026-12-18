#!/usr/bin/env bash
set -euo pipefail
d=$(cd "$(dirname "$0")" && pwd)
out=$2
mkdir -p "$out"
bash "$d/../device/compile.sh" "$1" "$d/device_sites.cpp" "$out/test" capture
for name in outside unknown mixed repeated; do
    grep -Fqx "Region $name: UNKNOWN" "$out/test.proof"
done
grep -Fqx 'Region writer: REJECTED' "$out/test.proof"
for name in packet scalar paired; do
    grep -Fqx "Region $name: ACCEPTED" "$out/test.proof"
done
test "$(grep -c 'call .*@cmdp_device_acquire(' "$out/test.ll")" = 3
if ! grep -qw avx512f /proc/cpuinfo; then
    echo 'Skipping execution of the AVX-512 packet tests on this CPU'
    exit 77
fi
clang++-14 -O2 -std=c++17 -pthread -I"$d/../include" "$d/device_cases.cpp" \
    "$d/../device/worker.cpp" "$out/test.o" -o "$out/device-tests"
"$out/device-tests"
