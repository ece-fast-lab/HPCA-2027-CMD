#!/usr/bin/env bash
# Shared live execution for the Figure 10 runners. The caller supplies matrix(),
# the selected databases and policies, artifact paths and reset arguments.
die() { echo "$*" >&2; exit 1; }
source "$ae/scripts/setup/cmdc/fig11-platform.sh"
check_fig11_platform
[[ -r /sys/devices/system/node/node2/meminfo ]] &&
    awk '$3=="MemTotal:" && $4>0 {ok=1} END {exit !ok}' /sys/devices/system/node/node2/meminfo ||
    die 'CXL node 2 must have online memory before starting the sweep'
exec {sweep_lock}>/run/lock/hpca2027-cmd-ae.lock
flock -n "$sweep_lock" || die 'Another AE sweep is active'
(cd "$ae/scripts" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/assets" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/software" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/kernel" && sha256sum -c --quiet SHA256SUMS)
for db in "${databases[@]}"; do
    case $db in
        redis) required=(redis-server redis-cli) ;;
        memcached) required=(memcached) ;;
        tarantool) required=(tarantool); python3 -c 'import yaml' ;;
    esac
    for program in "${required[@]}"; do
        command -v "$program" >/dev/null || die "Missing $program"
    done
done
if [[ " ${policies[*]} " == *" damon "* ]]; then
    PYTHONPATH="$lib/testing_scripts/test_page_mig" python3 -c 'from damon_policy import check_range; check_range()'
fi
mkdir -p "${CMD_AE_RESULTS:-$ae/results}/${here##*/}"
out=$(mktemp -d "${CMD_AE_RESULTS:-$ae/results}/${here##*/}/sweep-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
chmod 755 "$out"
echo "Results under $out"
matrix > "$out/matrix.tsv"
cp "$ae/scripts/SHA256SUMS" "$out/scripts_sha256.txt"
cp "$ae/software/SHA256SUMS" "$out/software_sha256.txt"
uname -r > "$out/kernel.txt"
cat /proc/cmdline > "$out/boot_cmdline.txt"
numactl --hardware > "$out/numa.txt"
bash "$ae/scripts/setup/build-helpers.sh" > "$out/build.log" 2>&1
previous=
while IFS=$'\t' read -r config policy db wl mode batch; do
    root="$out/$config/$policy"
    mkdir -p "$root"
    if [[ $config != "$previous" ]]; then
        python3 "$ae/scripts/setup/cmdc/setup_m5_dsa.py" --mode "$mode" --batch-size "$batch" --platform-tuning \
            --kernel-tree "$lib" --log-dir "$out/$config/setup" --apply "${reset[@]}" </dev/null \
            > "$out/$config/setup.log" 2>&1
        reset=()
        previous=$config
    fi
    bench=$db
    if [[ $db == memcached ]]; then bench=mcd; fi
    selector=$policy
    if [[ $policy == m5 ]]; then selector=static_m5; fi
    echo "Running $config $policy $db $wl"
    CMD_AE_LATENCY_ONLY=1 bash "$lib/testing_scripts/test_page_mig/run_case.sh" "$bench" "$mode" "$batch" "$wl" "$root" "$selector" </dev/null
    printf '%s\t%s\t%s\t%s\n' "$config" "$policy" "$db" "$wl" >> "$out/completed.tsv"
done < <(tail -n +2 "$out/matrix.tsv")
python3 "$here/collect.py" "$out"
if [[ -f $here/plot.py ]]; then
    python3 "$here/plot.py" "$out" || echo "Plotting failed; redraw with: bash $here/run.sh --plot $out" >&2
fi
echo "Results under $out/p99_99.csv"
