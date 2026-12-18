#!/usr/bin/env python3
"""Lock the Linux CPUFreq policy limits on every online SPR4 CPU."""
import argparse
from pathlib import Path
import sys
import time

TARGET_KHZ = 2_000_000
CPU_ROOT = Path('/sys/devices/system/cpu')


def online_policies(cpu_root=CPU_ROOT):
    policies = set()
    for interval in (cpu_root / 'online').read_text().strip().split(','):
        endpoints = [int(value) for value in interval.split('-')]
        for cpu in range(endpoints[0], endpoints[-1] + 1):
            policies.add((cpu_root / f'cpu{cpu}/cpufreq').resolve(strict=True))
    return sorted(policies)


def limits(policy):
    return tuple(int((policy / f'scaling_{bound}_freq').read_text()) for bound in ('min', 'max'))


def supported(policy):
    low, high = (int((policy / f'cpuinfo_{bound}_freq').read_text()) for bound in ('min', 'max'))
    table = policy / 'scaling_available_frequencies'
    if not low <= TARGET_KHZ <= high or (table.exists() and str(TARGET_KHZ) not in table.read_text().split()):
        raise ValueError(f'{policy.name} does not offer {TARGET_KHZ} kHz')


def set_limits(policy, low, high):
    old_low, old_high = limits(policy)
    # Expand the interval first if the requested interval lies above the current one.
    bounds = [('min', old_low, low), ('max', old_high, high)]
    if low > old_high:
        bounds.reverse()
    for bound, old, new in bounds:
        if old != new:
            (policy / f'scaling_{bound}_freq').write_text(f'{new}\n')
    # acpi-cpufreq can publish QoS updates asynchronously after sysfs write returns.
    deadline = time.monotonic() + 2
    while (current := limits(policy)) != (low, high):
        if time.monotonic() >= deadline:
            raise RuntimeError(f'{policy.name} read back {current}, expected {(low, high)} kHz')
        time.sleep(0.01)


def apply_lock():
    policies = online_policies()
    for policy in policies:
        supported(policy)
    previous = {}
    try:
        for policy in policies:
            previous[policy] = limits(policy)
            set_limits(policy, TARGET_KHZ, TARGET_KHZ)
        if online_policies() != policies:
            raise RuntimeError('online CPU policies changed during setup')
    except BaseException:
        for policy, original in reversed(previous.items()):
            try:
                set_limits(policy, *original)
            except (OSError, RuntimeError) as error:
                print(f'Failed to restore {policy.name}: {error}', file=sys.stderr)
        raise
    return policies


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--apply', action='store_true', help='set and verify both limits (default only reports them)')
    args = cli.parse_args()
    try:
        for policy in apply_lock() if args.apply else online_policies():
            low, high = limits(policy)
            print(f'{policy.name} min_khz={low} max_khz={high} target_khz={TARGET_KHZ}')
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
