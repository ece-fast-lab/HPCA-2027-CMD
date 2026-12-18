#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
export PYTHONDONTWRITEBYTECODE=1
if [[ ${1:-} == --single-sweep ]]; then shift; fi
case ${1:-} in
  --plot) shift; exec python3 -B scripts/exp-10d/plot.py "$@" ;;
  --build) shift; [[ $# == 0 ]] || exit 2; exec bash scripts/exp-10d/build.sh ;;
  *) exec python3 -B -u scripts/exp-10d/sweep.py "$@" ;;
esac
