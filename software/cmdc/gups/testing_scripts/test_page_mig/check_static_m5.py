#!/usr/bin/env python3
"""Read-only preflight/snapshot for SPR4's MMIO static_m5 migration path.

CSR24 must already be disabled from a verified quiescent state. This utility
never changes registers and cannot prove that an earlier DMA has drained.
Only control/status registers are read; the destructive PFN queue is untouched.
"""

import argparse
import ctypes
import json
import mmap
import os
from pathlib import Path
import struct
import subprocess


def copy_queue(device, minimum_batch, sysfs=Path('/sys/bus/dsa/devices')):
    """Read the selected kernel migrate queue; never configure resources."""
    queues = [q for q in sysfs.glob(f'wq{device[3:]}.*')
              if (q / 'driver_name').read_text().strip() == 'migrate']
    if len(queues) != 1:
        raise ValueError(f'expected one migrate queue on {device}, found {len(queues)}')
    queue = queues[0]
    values = {name: (queue / name).read_text().strip() for name in
              ('state', 'type', 'mode', 'max_batch_size', 'size')}
    if (sysfs / device / 'state').read_text().strip() != 'enabled' or any(
            values[name] != value for name, value in
            (('state', 'enabled'), ('type', 'kernel'), ('mode', 'dedicated'))):
        raise ValueError('DSA migrate queue is not enabled, dedicated and kernel-owned')
    if (queue / 'driver').resolve() != Path('/sys/bus/dsa/drivers/migrate'):
        raise ValueError('DSA queue is not bound to the migrate driver')
    if int(values['max_batch_size']) < minimum_batch:
        raise ValueError(f'{queue.name} max_batch_size must be >= {minimum_batch}')
    return {'name': queue.name, **values}


def snapshot(args):
    errors = []
    report = {"valid": False, "bar": str(args.bar), "errors": errors}
    for name in ("pfn_shm", "cxl_migrate_pfn_cnt", "cxl_migrate_node", "cxl_migrate_batch"):
        if not (Path("/proc") / name).exists():
            errors.append("missing /proc/" + name)
    module = Path("/sys/module/page_migrate")
    if not module.exists():
        errors.append("page_migrate is not loaded")
    else:
        for field in ("vermagic", "srcversion"):
            value = subprocess.check_output(
                ["modinfo", "-F", field, str(args.module_path)], text=True).strip()
            report[field] = value
        if not report["vermagic"] or report["vermagic"].split()[0] != os.uname().release:
            errors.append("page_migrate.ko does not match the running kernel release")
        loaded = (module / "srcversion").read_text().strip()
        report["loaded_srcversion"] = loaded
        if not loaded or loaded != report["srcversion"]:
            errors.append("loaded page_migrate differs from the checked module file")
    for name, expected in (("cxl_migrate_node", "0"), ("cxl_migrate_batch", "2048"),
                           ("cxl_migrate_mode", "1"), ("cxl_offload_mode", str(args.mode))):
        path = Path("/proc") / name
        if path.exists():
            value = path.read_text().strip()
            report[name] = value
            if value != expected:
                errors.append(f"{path} must be {expected}, found {value}")
        else:
            errors.append("missing " + str(path))
    report['copy_backend'] = {0: 'cpu', 16: 'cpu', 66: 'cxl', 82: 'cxl', 4: 'dsa', 84: 'dsa'}[args.mode]
    if args.batch_size is not None:
        outer = Path('/proc/offload_migrate_batch_size').read_text().strip()
        report['outer_batch_size'] = outer
        if outer != str(args.batch_size):
            errors.append(f'outer batch must be {args.batch_size}, found {outer}')
    if args.mode in (4, 84):
        chunk = Path('/sys/module/idxd_migrate/parameters/chunk_pages').read_text().strip()
        report['chunk_pages'] = chunk
        if chunk != '32':
            errors.append('static_m5 DSA experiments require chunk_pages=32')
    if args.mode == 4:
        outer = args.batch_size or int(Path('/proc/offload_migrate_batch_size').read_text())
        report['completion_group'] = 'whole_eligible_batch'
        report['requested_outer_batch'] = outer
        report['dsa_queue'] = copy_queue(args.device, outer)
    with args.bar.open("rb", buffering=0) as stream:
        with mmap.mmap(stream.fileno(), 4096, flags=mmap.MAP_SHARED,
                       prot=mmap.PROT_READ) as bar:
            report["csr"] = {str(index): struct.unpack_from("<Q", bar, index * 8)[0]
                             for index in (3, 8, 9, 24, 25, 27, 35, 60, 65)}
    if report["csr"]["60"] & (1 << 31):
        errors.append("hardware prefetch is enabled in CSR60")
    if report["csr"]["24"] != 0:
        errors.append("CSR24 is armed: stop; do not clear a live HAPB writer")
    if report["csr"]["27"] != 0:
        errors.append("HAPB valid-count CSR27 is nonzero")
    if args.mode in (66, 82) and report.get('cxl_offload_mode') == str(args.mode) and report['csr']['25']:
        pair = Path('/proc/hppb_dst_addr_buf').read_bytes()
        if len(pair) != 8:
            errors.append('Type2 kernel pair-buffer address unavailable')
        else:
            report['kernel_pair_buffer'] = struct.unpack('<Q', pair)[0]
            if not report['kernel_pair_buffer'] or report['csr']['25'] != report['kernel_pair_buffer']:
                errors.append('CSR25 does not match the kernel Type2 pair buffer')
        # proc reports an eight-byte read ABI, but its mmap ABI covers two
        # pages. libc mmap avoids Python's regular-file length restriction.
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_long)
        libc.mmap.restype = ctypes.c_void_p
        libc.munmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
        libc.munmap.restype = ctypes.c_int
        with Path('/proc/hint_buf').open('rb', buffering=0) as stream:
            hint = stream.read(8)
            if len(hint) != 8:
                raise ValueError('Type2 kernel hint-buffer address unavailable')
            report['kernel_hint_buffer'] = struct.unpack('<Q', hint)[0]
            if not report['kernel_hint_buffer'] or report['csr']['65'] != report['kernel_hint_buffer']:
                errors.append('CSR65 does not match the kernel Type2 hint doorbell')
            pointer = libc.mmap(None, 8192, mmap.PROT_READ, mmap.MAP_SHARED, stream.fileno(), 0)
            if pointer == ctypes.c_void_p(-1).value:
                raise OSError(ctypes.get_errno(), 'Type2 hint mmap failed')
            try:
                report['issued_copy_groups'] = ctypes.c_uint32.from_address(pointer).value
            finally:
                if libc.munmap(pointer, 8192):
                    raise OSError(ctypes.get_errno(), 'Type2 hint munmap failed')
        if report['issued_copy_groups'] != report['csr']['35']:
            errors.append('Type2 issued/completed group counters differ; copy drain is unconfirmed')
        report['completion_group_pages'] = 32
    elif args.mode in (66, 82):
        errors.append('Type2 engine is not initialized; select the Type2 mode through guarded setup first')
    if args.require_idle:
        if report["csr"]["8"] or report["csr"]["9"]:
            errors.append("tracker rates are enabled before/after the experiment")
        state = subprocess.run(["pgrep", "-x", "m5_manager"], capture_output=True, text=True)
        if state.returncode != 1:
            errors.append("m5_manager is active or its state could not be checked")
    report["valid"] = not errors
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bar", type=Path,
                        default=Path("/sys/devices/pci0000:43/0000:43:00.1/resource2"))
    parser.add_argument("--module-path", type=Path,
                        default=Path(__file__).resolve().parents[5] / "build/exp-10d/page_migrate.ko")
    parser.add_argument("--require-idle", action="store_true")
    parser.add_argument("--mode", type=int, choices=(0, 4, 16, 66, 82, 84), default=84,
                        help="required copy selector (default 84)")
    parser.add_argument("--batch-size", type=int, choices=(1, *range(32, 513, 32)),
                        help="required outer batch; CPU outer 1 or 512")
    parser.add_argument("--device", default="dsa0")
    args = parser.parse_args()
    if args.mode == 0:
        if args.batch_size not in (None, 1, 512):
            parser.error('CPU experiments require outer batch 1 or 512')
        args.batch_size = args.batch_size or 1
    elif args.mode == 16:
        if args.batch_size not in (None, 512):
            parser.error('CPU split-unmap experiment requires outer batch 512')
        args.batch_size = 512
    elif args.batch_size == 1:
        parser.error('outer batch 1 is supported here only with CPU mode 0')
    if not args.device.startswith('dsa') or not args.device[3:].isdigit():
        parser.error('device must be dsaN')
    try:
        report = snapshot(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report = {"valid": False, "errors": [str(error)]}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
