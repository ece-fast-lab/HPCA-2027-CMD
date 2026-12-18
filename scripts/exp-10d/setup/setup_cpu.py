#!/usr/bin/env python3
"""Select CPU copy with the requested outer batch after guarded M5 setup.

A warm transition from Type2 verifies the hardware completion counter before
selecting CPU copy. The GUPS runner uses setup_m5_dsa.py to prepare the tracker.
"""
import argparse
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import subprocess

from setup_m5_dsa import CMD_C_SETUP, REPO, check_idle, check_topology, require, read, static_m5_mmio


SETTINGS = {'cxl_offload_mode': 0, 'cxl_migrate_mode': 1,
            'offload_migrate_batch_size': 1}
MANAGER_LOCK_PATH = Path('/run/lock/m5_manager.lock')


def acquire_manager_lock(inherited_fd=None):
    if inherited_fd is None:
        fd = os.open(MANAGER_LOCK_PATH,
                     os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    else:
        actual, expected = os.fstat(inherited_fd), MANAGER_LOCK_PATH.stat()
        require((actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino),
                'inherited manager lock is not /run/lock/m5_manager.lock')
        fd = os.dup(inherited_fd)
    lock = os.fdopen(fd, 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        lock.close()
        raise
    return lock


def configure(settings, apply=False):
    check_idle()
    check_topology()
    before = {}
    for name in settings:
        path = Path('/proc', name)
        require(path.is_file(), 'missing ' + str(path))
        before[name] = read(path)
    report = {'apply': apply, 'copy_backend': 'cpu', 'before': before,
              'planned_selectors': settings,
              'type2_drain_check_required': bool(int(before['cxl_offload_mode']) & 3)}
    if not apply:
        return report
    # Refuse an unprepared/active FPGA before changing any migration selector.
    subprocess.run(['bash', CMD_C_SETUP/'setup_static_m5.sh',
                    '--dry-run'], check=True)
    check_idle()
    previous_mode = int(before['cxl_offload_mode'])
    if previous_mode & 3:
        require(previous_mode in (66, 82),
                'warm CXL transition requires the Type2 CSR drain check; '
                'other CXL modes need a separate confirmed drain/reset procedure')
        # The CSR backend's setter already initialized these buffers. Read the existing
        # issued/completed counters before hiding that state behind a CPU selector.
        subprocess.run(['python3', REPO/'testing_scripts/test_page_mig/check_static_m5.py',
                        '--require-idle', '--mode', str(previous_mode), '--batch-size',
                        before['offload_migrate_batch_size']], check=True)
        report['type2_drain_checked'] = True
    require(read(Path('/proc/cxl_offload_mode')) == before['cxl_offload_mode'],
            'copy mode changed during CPU setup; no selectors changed')
    # Disable offload first, so changing batch size cannot select a tiny CXL
    # or DSA request. The remaining selectors cannot enable a copy engine.
    for name, value in settings.items():
        path = Path('/proc', name)
        if read(path) != str(value):
            path.write_text(str(value) + '\n')
        require(read(path) == str(value), 'selector readback failed: ' + name)
    report['after'] = {name: read(Path('/proc', name)) for name in settings}
    return report


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    action = cli.add_mutually_exclusive_group()
    action.add_argument('--apply', action='store_true')
    action.add_argument('--dry-run', action='store_true')
    action.add_argument('--plan', action='store_true', help='offline plan; no host reads or root required')
    cli.add_argument('--mode', type=int, choices=(0, 16), default=0)
    cli.add_argument('--batch-size', type=int, choices=(1, 512), default=1)
    cli.add_argument('--lock-fd', type=int, help=argparse.SUPPRESS)
    cli.add_argument('--manager-lock-fd', type=int, help=argparse.SUPPRESS)
    args = cli.parse_args()
    if args.mode == 16 and args.batch_size != 512:
        cli.error('CPU split-unmap experiment requires outer batch 512')
    settings = dict(SETTINGS, cxl_offload_mode=args.mode, offload_migrate_batch_size=args.batch_size)
    if args.plan:
        print(json.dumps({'offline_plan': True, 'copy_backend': 'cpu',
                          'planned_selectors': settings}, indent=2))
        return 0
    if os.geteuid():
        cli.error('run with sudo after guarded static_m5 tracker setup')
    if (args.lock_fd is not None or args.manager_lock_fd is not None) and not args.apply:
        cli.error('inherited lock descriptors are only valid with --apply')
    with ExitStack() as locks:
        if args.apply:
            locks.enter_context(static_m5_mmio.acquire_lock(args.lock_fd))
            # An inherited experiment lock does not imply ownership of the
            # manager lock: benchmark wrappers pass only the experiment lock.
            locks.enter_context(acquire_manager_lock(args.manager_lock_fd))
        print(json.dumps(configure(settings, args.apply), indent=2))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f'setup_cpu: {error}')
