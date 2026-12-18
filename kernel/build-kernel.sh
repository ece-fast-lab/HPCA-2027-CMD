#!/usr/bin/env bash
# Reproduce the packaged upstream tree. Installing the kernel is a separate administrator action.
set -euo pipefail
case "${1:---help}" in
    --source|--compile) action=$1 ;;
    --help|-h) echo 'build-kernel.sh --source|--compile [--series]   (fetch v6.11 and verify the release patch or ordered series)'; exit 0 ;;
    *) exit 2 ;;
esac
[[ $# == 1 || ( $# == 2 && $2 == --series ) ]] || { echo 'Expected [--series]' >&2; exit 2; }
ae=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source_tree=$ae/build/linux
output_tree=$ae/build/kernel
base=98f7e32f20d28ec452afb208f9cffc08448a2652
expected=23f271f26759aa87648dace3c6d915a9e8b0c146
release=6.11.0-mig-offload-no-dbg-snc-type2-ab
(cd "$ae/kernel" && sha256sum -c SHA256SUMS)
mkdir -p "$ae/build"
if [[ ! -d $source_tree ]]; then
    git clone --depth 1 --branch v6.11 https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git "$source_tree"
fi
cd "$source_tree"
[[ $(git rev-parse HEAD) == "$base" ]] || { echo 'Unexpected Linux base commit' >&2; exit 1; }
git diff --quiet || { echo 'Source has unstaged edits' >&2; exit 1; }
if [[ $(git write-tree) != "$expected" ]]; then
    git diff --cached --quiet || { echo 'Source index differs from the AE tree' >&2; exit 1; }
    if [[ ${2:-} == --series ]]; then
        # Check all intermediate trees in a private index before touching Linux.
        scratch=$(mktemp -d "$ae/build/series.XXXXXXXX")
        trap 'rm -f -- "$scratch/index" "$scratch/index.lock"; rmdir -- "$scratch"' EXIT
        (
            export GIT_INDEX_FILE=$scratch/index
            git read-tree "$base"
            while read -r tree patch; do
                git apply --whitespace=nowarn --cached "$ae/kernel/$patch"
                [[ $(git write-tree) == "$tree" ]] || { echo "Wrong tree after $patch" >&2; exit 1; }
            done < "$ae/kernel/series.trees"
            [[ $(git write-tree) == "$expected" ]]
        )
        while read -r patch; do
            git apply --whitespace=nowarn --index "$ae/kernel/$patch"
        done < "$ae/kernel/series"
    else
        git apply --whitespace=nowarn --index "$ae/kernel/linux-v6.11-e9c781706-release.patch"
    fi
fi
[[ $(git write-tree) == "$expected" ]]
echo "Verified AE source tree $expected"
[[ $action == --compile ]] || exit 0
mkdir -p "$output_tree"
if [[ ! -e $output_tree/.config ]]; then cp "$ae/kernel/spr4.config" "$output_tree/.config"; fi
grep -Fxq 'CONFIG_LOCALVERSION="-type2-ab"' "$output_tree/.config" || {
    echo 'Move the old build/kernel folder aside and rerun with the supplied type2-ab configuration' >&2; exit 1;
}
make O="$output_tree" LOCALVERSION= olddefconfig
actual=$(make -s --no-print-directory O="$output_tree" LOCALVERSION= kernelrelease)
[[ $actual == "$release" ]] || { echo "Unexpected kernel release $actual" >&2; exit 1; }
make O="$output_tree" LOCALVERSION= -j"$(nproc)" bzImage modules
echo "$output_tree/arch/x86/boot/bzImage ($actual)"
