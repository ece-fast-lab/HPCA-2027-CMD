#!/usr/bin/env bash
# CMD-P uses a different topology from the migration experiments.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 -B "$here/../../software/cmdp/setup.py" "$@"
