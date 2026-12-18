#!/usr/bin/env python3
"""Prepare the SPR4 MMIO tracker with migration stopped.

Before clearing an armed writer or initializing addresses, confirm a shared
CSR and HAPB reset with tracking off since reset. This command cannot drain
outstanding writes. A zero CSR3 count alone cannot confirm an idle writer.
CSR11 resets only the BRAM queue index. See scripts/setup/README.md.
"""

import argparse
import ctypes
import fcntl
import json
import mmap
import os
from pathlib import Path
import struct
import time


DEVICE = Path('/sys/bus/pci/devices/0000:43:00.1')
LOCK_PATH = Path('/run/lock/page_mig_testing.lock')
ADDRESS_REGISTERS = {10: 0x8080000000, 13: 0x0200000000, 14: 0x380000000}
REGISTERS = (0, 3, 6, 8, 9, 10, 13, 14, 24, 25, 27, 32, 35, 60, 65)
# Linux /proc/PID/comm exposes at most 15 visible bytes of a task name.
ACTIVE_TASK_NAMES = {name[:15] for name in
                     ('m5_manager', 'redis-server', 'memcached', 'tarantool',
                      'm5_migration_check', 'm5_observe')}


def snapshot(mapping):
    return {index: struct.unpack_from('<Q', mapping, index * 8)[0]
            for index in REGISTERS}


def idle_processes():
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            name = (proc / 'comm').read_text().strip()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if name in ACTIVE_TASK_NAMES or name.startswith('kdamond'):
            raise RuntimeError(f'active {name} process {proc.name}; stop it normally first')


def inspect(mapping, initialize_addresses=False):
    samples = []
    for _ in range(3):
        idle_processes()
        sample = snapshot(mapping)
        if sample[8] or sample[9] or sample[60] & (1 << 31):
            raise RuntimeError('tracker queries or WPPP are enabled; no registers changed')
        if not initialize_addresses and (sample[10] != ADDRESS_REGISTERS[10] or
                                         sample[14] != ADDRESS_REGISTERS[14]):
            raise RuntimeError('unexpected SPR4 address conversion; no registers changed')
        if sample[65] == 0xFEDCBA000208ABCD:
            raise RuntimeError('CSR65 is unsupported; wrong register implementation')
        samples.append(sample)
        time.sleep(0.2)
    if samples[-1][0] <= samples[0][0]:
        raise RuntimeError('FPGA clock counter did not advance')
    watched = (3, 6, 8, 9, 10, 13, 14, 24, 27, 60)
    if any(any(s[i] != samples[0][i] for i in watched) for s in samples[1:]):
        raise RuntimeError('tracker state changed while inspecting; no registers changed')
    if samples[-1][24]:
        if any(samples[-1][i] for i in (3, 6, 27)):
            raise RuntimeError('armed HAPB has tracker history; this tool cannot prove drain. '
                               'A coordinated hardware reset/idle procedure is required.')
        state = 'armed_never_produced'
    else:
        if samples[-1][27]:
            raise RuntimeError('CSR24 is zero but HAPB count is not reset')
        state = 'disabled'
    return samples, state


def planned_writes(sample, initialize_addresses, reset_confirmed):
    writes = [(24, 0)] if sample[24] else []
    if initialize_addresses:
        writes.extend((index, value) for index, value in ADDRESS_REGISTERS.items()
                      if sample[index] != value)
    if writes:
        if not reset_confirmed:
            raise RuntimeError('establish shared CSR/HAPB reset history and use '
                               '--shared-reset-confirmed before changing registers')
        if any(sample[index] for index in (3, 6, 8, 9, 27)) or sample[60] & (1 << 31):
            raise RuntimeError('register initialization requires unused tracker/HAPB '
                               'counters and disabled rates/prefetch; no registers changed')
    return writes


def apply_writes(mapping, expected, writes):
    idle_processes()
    now = snapshot(mapping)
    if any(now[i] != expected[i] for i in (3, 6, 8, 9, 10, 13, 14, 24, 27, 60)):
        raise RuntimeError('state changed before write; no registers changed')
    for index, value in writes:
        register = ctypes.c_uint64.from_buffer(mapping, index * 8)
        register.value = value
        del register
        if snapshot(mapping)[index] != value:
            raise RuntimeError(f'CSR{index} readback failed')
    time.sleep(0.2)
    after = snapshot(mapping)
    if any(after[i] for i in (3, 6, 8, 9, 24, 27)) or after[60] & (1 << 31):
        raise RuntimeError('unexpected tracker activity after preparation')
    return after


def acquire_lock(inherited_fd=None):
    if inherited_fd is None:
        fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        lock = os.fdopen(fd, 'a')
    else:
        actual, expected = os.fstat(inherited_fd), LOCK_PATH.stat()
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise RuntimeError('inherited experiment lock is not the expected lock file')
        lock = os.fdopen(os.dup(inherited_fd), 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='disable an unused HAPB writer; never enable tracking')
    mode.add_argument('--dry-run', action='store_true', help='read-only inspection (default)')
    parser.add_argument('--shared-reset-confirmed', action='store_true',
                        help='confirm CSR and HAPB share the last hardware reset; required to clear an armed writer')
    parser.add_argument('--initialize-addresses', action='store_true',
                        help='also initialize SPR4 CSR10/13/14 after a confirmed unused shared reset')
    parser.add_argument('--lock-fd', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('run with sudo; the PCI BAR is root-readable')
    if (DEVICE / 'vendor').read_text().strip() != '0x8086' or (DEVICE / 'device').read_text().strip() != '0x0ddb':
        raise RuntimeError('unexpected PCI device')
    lock = None
    if args.apply:
        lock = acquire_lock(args.lock_fd)
    elif args.lock_fd is not None:
        parser.error('--lock-fd is only valid with --apply')
    fd = os.open(DEVICE / 'resource2', os.O_RDONLY)
    with mmap.mmap(fd, 4096, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ) as mapping:
        samples, state = inspect(mapping, args.initialize_addresses)
    os.close(fd)
    writes = planned_writes(samples[-1], args.initialize_addresses,
                            args.shared_reset_confirmed if args.apply else True)
    report = {'hardware_source': 'b4784c19b1f198ac1e3380f0a85cd321caa207e0',
              'mode': 'apply' if args.apply else 'dry-run', 'initial_state': state,
              'samples': [{str(i): hex(v) for i, v in s.items()} for s in samples],
              'planned_writes': [{'csr': i, 'value': hex(v)} for i, v in writes],
              'reset_confirmation_required': bool(writes), 'writes': []}
    if args.apply and writes:
        fd = os.open(DEVICE / 'resource2', os.O_RDWR)
        with mmap.mmap(fd, 4096, flags=mmap.MAP_SHARED,
                       prot=mmap.PROT_READ | mmap.PROT_WRITE) as mapping:
            after = apply_writes(mapping, samples[-1], writes)
            report['writes'] = [{'csr': i, 'value': hex(v)} for i, v in writes]
            report['after'] = {str(i): hex(v) for i, v in after.items()}
        os.close(fd)
    report['ready'] = not writes or bool(report['writes'])
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f'static_m5_mmio: {exc}')
