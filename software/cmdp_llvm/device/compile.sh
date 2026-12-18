#!/usr/bin/env bash
# Transform the application first. Link/integrate the encoder only after proof.
set -euo pipefail
if (( $# != 4 )); then
    echo "usage: $0 CmdPPass.so input.cpp output-prefix {capture|device}" >&2
    exit 2
fi
plugin=$1
src=$2
out=$3
d=$(cd "$(dirname "$0")" && pwd)
flags=(-std=c++17 -O2 -march=skylake-avx512 -fno-discard-value-names -fno-exceptions
       -I"$d" -I"$d/../include" -emit-llvm -c)
case "$4" in
    capture) mode=(-DCMDP_CAPTURE) ;;
    device) mode=() ;;
    *) exit 2 ;;
esac
mkdir -p "$(dirname "$out")"
clang++-14 "${flags[@]}" -g "$src" -o "$out.bc"
CMDP_REPORT="$out.proof" opt-14 -load-pass-plugin="$plugin" -passes=cmdp-device,verify \
    "$out.bc" -o "$out.checked.bc"
clang++-14 "${flags[@]}" "${mode[@]}" "$d/lower.cpp" -o "$out.backend.bc"
llvm-link-14 "$out.checked.bc" "$out.backend.bc" -o "$out.linked.bc"
# Keep only the application entry points. None of the backend helpers may be
# externally callable from the executable.
exports=$(llvm-nm-14 --defined-only --extern-only "$out.checked.bc" | awk '$2=="T" || $2=="W"{print $3}' | paste -sd, -)
test -n "$exports"
opt-14 -internalize-public-api-list="$exports" \
    -passes='internalize,always-inline,default<O3>,globaldce,verify' \
    "$out.linked.bc" -o "$out.final.bc"
llvm-dis-14 "$out.final.bc" -o "$out.ll"
clang++-14 -O3 -march=skylake-avx512 -c "$out.final.bc" -o "$out.o"
llvm-objdump-14 -drC "$out.o" > "$out.asm"
if grep -Eq 'cmdp_(lower|.*candidate|hint_region|register_region)|strcmp' "$out.asm"; then
    echo "Unexpected unlowered symbol or hot-path lookup" >&2
    exit 1
fi
