#!/usr/bin/env python3
"""Configure Type2 CSR selectors after guarded static_m5 setup."""
import argparse
import ctypes
import json
import mmap
from pathlib import Path
import struct
import subprocess
import sys
import time

from setup_m5_dsa import CMD_C_SETUP, REPO, check_idle, check_topology, mtrr_plan, require, read


def configure_hint_snoop():
    """Point deployed RTL's CSR65 at the drained kernel hint doorbell."""
    hint = struct.unpack('<Q', Path('/proc/hint_buf').read_bytes())[0]
    pair = struct.unpack('<Q', Path('/proc/hppb_dst_addr_buf').read_bytes())[0]
    require(hint and pair, 'Type2 kernel buffers are unavailable')
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, ctypes.c_long)
    libc.mmap.restype = ctypes.c_void_p
    libc.munmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
    libc.munmap.restype = ctypes.c_int
    with Path('/proc/hint_buf').open('rb', buffering=0) as hf, \
         Path('/sys/bus/pci/devices/0000:43:00.1/resource2').open('r+b', buffering=0) as bf, \
         mmap.mmap(bf.fileno(), 4096, flags=mmap.MAP_SHARED,
                   prot=mmap.PROT_READ | mmap.PROT_WRITE) as bar:
        pointer = libc.mmap(None, 8192, mmap.PROT_READ, mmap.MAP_SHARED, hf.fileno(), 0)
        if pointer == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_errno(), 'Type2 hint mmap failed')
        try:
            def csr(index):
                return struct.unpack_from('<Q', bar, index*8)[0]
            check_idle()
            issued = ctypes.c_uint32.from_address(pointer).value
            require(issued == csr(35), 'Type2 issued/completed counts differ; do not change CSR65')
            require(csr(25) == pair, 'CSR25 differs from the kernel Type2 pair buffer')
            require(not any(csr(i) for i in (8, 9, 24, 27)) and not csr(60) & (1 << 31),
                    'tracker/HAPB/prefetch must be disabled before Type2 setup')
            before = csr(65)
            require(before != 0xFEDCBA000208ABCD, 'CSR65 is unsupported by this FPGA')
            if before != hint:
                # Program CSR65 with the host physical address from /proc/hint_buf.
                register = ctypes.c_uint64.from_buffer(bar, 65*8)
                register.value = hint
                del register
                require(csr(65) == hint, 'Type2 hint-snoop CSR65 readback failed')
                time.sleep(0.02)
            require(csr(35) == issued and ctypes.c_uint32.from_address(pointer).value == issued,
                    'Type2 copy activity changed during setup')
            print(json.dumps({'hint_snoop_csr': 65, 'before': before, 'after': csr(65),
                              'kernel_hint_physical': hint, 'drained_groups': issued}))
        finally:
            if libc.munmap(pointer, 8192):
                raise OSError(ctypes.get_errno(), 'Type2 hint munmap failed')


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    action = cli.add_mutually_exclusive_group()
    action.add_argument('--apply', action='store_true')
    action.add_argument('--dry-run', action='store_true')
    cli.add_argument('--batch-size', type=int, choices=range(32, 513, 32), default=64)
    cli.add_argument('--mode', type=int, choices=(66, 82), default=82)
    args = cli.parse_args()
    check_idle()
    check_topology()
    settings = {'offload_migrate_batch_size': args.batch_size,
                'cxl_migrate_mode': 1, 'cxl_offload_mode': args.mode}
    for name in settings:
        require(Path('/proc', name).is_file(), 'missing /proc/' + name)
    print(f'Type2 CSR copy, selector {args.mode}, completion group 32')
    if not args.apply:
        print(json.dumps({'apply': False, 'planned_selectors': settings,
                          'hint_mtrr': 'ensure existing kernel hint buffer is uncachable on apply',
                          'hint_snoop': 'set CSR65 to kernel hint host PA after confirming copy drain'}, indent=2))
        return 0
    # The FPGA address initialization and HAPB disable happen in the combined
    # setup first. Selecting a CSR copy mode asks the kernel to allocate its own pair and
    # hint buffers and program CSR25; user space never programs the pair head.
    subprocess.run(['bash', CMD_C_SETUP/'setup_static_m5.sh', '--dry-run'], check=True)
    for name, value in settings.items():
        path = Path('/proc', name)
        if read(path) != str(value):
            path.write_text(str(value) + '\n')
        require(read(path) == str(value), 'selector readback failed: ' + name)
    # Type2's hint doorbell is in CXL memory. Preserve the established 8 KiB
    # uncachable MTRR so the FPGA observes CPU writes without a cache flush.
    entry = mtrr_plan()
    if entry is not None:
        Path('/proc/mtrr').write_text(entry + '\n')
    require(mtrr_plan() is None, 'uncachable hint-buffer MTRR readback failed')
    configure_hint_snoop()
    subprocess.run(['python3', REPO/'testing_scripts/test_page_mig/check_static_m5.py',
                    '--require-idle', '--mode', str(args.mode), '--batch-size', str(args.batch_size)], check=True)
    print('Type2 selectors, pair buffer, hint MTRR and CSR65 ready; tracking remains disabled.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f'setup_type2: {error}')
