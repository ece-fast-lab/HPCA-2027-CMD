#!/usr/bin/env bash
# MMIO tracker preparation only; DSA queues are configured by setup_dsa.sh.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$script_dir/static_m5_mmio.py" "$@"
