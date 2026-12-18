#!/usr/bin/env bash
# Standalone application build and packet tests. No device access.
set -euo pipefail
ae=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
[[ $# == 0 ]] || { echo "usage: build-cmdp-apps.sh" >&2; exit 2; }
exec make --no-print-directory -j3 -C "$ae/software/cmdp/apps" OUT="$ae/build/cmdp" test
