"""Orchestrate one Figure 12 sweep under the shared SPR4 hardware locks."""
import argparse
import csv
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import cmdp_host as hw
import setup
import scaling
from validate import BASELINE, BUILD_A, CONFIGS, SIZES, collect, label, matrix, read_case, table

WATCH = (60, 63, 66, 69, 70, 76, 86, 92, 95)
BINARY = setup.BUILD / 'cmdp_bench'


def programming(path):
    if path is None:
        return dict(commit='unrecorded')
    data = json.loads(path.read_text())
    if data.get('commit') == scaling.FID1:
        scaling.validate_receipt(data, [], BUILD_A)
        return data
    hw.require(data['target'].upper() == 'SPR4' and data['programmer_success'] is True and
               data['returncode'] == 0 and data['commit'] in (BASELINE, BUILD_A) and
               len(bytes.fromhex(data['pof_sha256'])) == 32, 'Invalid SPR4 programming receipt')
    return {k:data[k] for k in ('commit', 'job', 'seed', 'pof_sha256', 'finished') if k in data}


def measure(bar, folder, command, *, timeout=45, filename='bench.jsonl',
            watch_regs=WATCH, cpus=(setup.CPU,), interval=0.2):
    with (folder / filename).open('x') as log, (folder / 'errors.log').open('x') as err, \
            (folder / 'progress.tsv').open('x', buffering=1) as stream:
        writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
        writer.writerow(('time_ns', *watch_regs, 'msr', *(f'msr{cpu}' for cpu in cpus[1:])))
        def watch():
            writer.writerow([time.monotonic_ns(), *(hw.reg_read(bar, r) for r in watch_regs),
                             *(hw.msr(cpu, 0x1a4) for cpu in cpus)])
        watch()
        child = subprocess.Popen(command, start_new_session=True, stdout=log, stderr=err)
        try:
            start = time.monotonic()
            next_lock = start
            while child.poll() is None:
                hw.require(time.monotonic() - start < timeout, 'Benchmark timed out')
                try:
                    child.wait(timeout=interval)
                except subprocess.TimeoutExpired:
                    pass
                watch()
                if time.monotonic() >= next_lock:
                    hw.require_core_clock()
                    next_lock = time.monotonic() + 1
            watch()
            return child.returncode
        finally:
            if child.poll() is None:
                hw.stop_child(child)


def restore_offset(bar, before):
    for reg in (17, 66):
        hw.reg_write(bar, reg, before[reg])
    native = ctypes.CDLL(str(setup.BUILD / 'libcmdp_flush.so'))
    native.flush_atc.argtypes = [ctypes.c_void_p]
    native.flush_atc.restype = ctypes.c_int
    addr = ctypes.addressof(ctypes.c_char.from_buffer(bar))
    hw.require(native.flush_atc(addr) == 0, 'ATC restore flush did not complete')


def run_one(root, bar, buffers, meta, row):
    folder = root / 'raw' / label(row)
    record = hw.Evidence(folder)
    setup.check_idle(bar)
    hw.require(setup.placement() == buffers, 'Buffer placement changed')
    fid1 = meta['commit'] == scaling.FID1
    regs = (10, 15, 16, 17, 18, 60, 61, 62, 63, 64, 66, 68,
            *range(69, 108 if fid1 else 105 if meta['commit'] == BUILD_A else 96))
    before = {i:hw.reg_read(bar, i) for i in regs}
    if fid1:
        hw.require(before[105] == scaling.SIGNATURE, 'Expected FID1 in VA mode')
    hw.require((before[10], before[15], before[16], before[64]) ==
               (buffers['source_pa'], 0, hw.BUFFER_BYTES, buffers['hint_pa'] + 4096),
               'Physical guard or doorbell changed')
    pa = buffers['source_pa' if row['node'] else 'local_pa']
    command = [str(BINARY), row['experiment'], str(row['node']), str(row['size_mib']),
               'cmdp' if row['cmdp'] else 'cpu', str(pa)]
    info = dict(command=command, row=row, boot=meta['boot'], binary=meta['binary'],
                commit=meta['commit'], buffers=buffers, before=before, start=hw.stamp(),
                prefetch_before=setup.prefetch(bool(row['hwpf'])), clock_before=hw.require_core_clock())
    record.save('counters.json', info)
    try:
        info['rc'] = measure(bar, folder, command, watch_regs=WATCH + ((105, 106, 107) if fid1 else ()))
    finally:
        hw.reg_write(bar, 60, 0)
        hw.wait_quiet(bar)
        info.update(after={i:hw.reg_read(bar, i) for i in regs}, end=hw.stamp(),
                    end_boot=setup.BOOT.read_text().strip(), prefetch_after=setup.prefetch_values(),
                    clock_after=hw.require_core_clock())
        record.save('counters.json', info)
        setup.check_idle(bar)
        if row['cmdp']:
            restore_offset(bar, before)
        setup.prefetch(False)
    hw.require(info['rc'] == 0, f"Worker failed. See {folder / 'errors.log'}")
    result, _ = read_case(folder, row)
    record.save('result.json', result)
    return result


def run(args, rows):
    programmed = programming(args.receipt)
    with setup.exclusive():
        setup.build()
        root = setup.sweep_dir(args.exp)
        print(root, flush=True)
        with (root / 'matrix.tsv').open('x') as stream:
            table(stream, rows, '\t')
        meta = dict(experiment=args.exp, case=args.case, mib=args.size_mib, boot=setup.BOOT.read_text().strip(),
                    kernel=os.uname().release, host=os.uname().nodename, command_line=Path('/proc/cmdline').read_text(),
                    binary=hw.sha256(BINARY), start=hw.stamp(), programming=programmed, commit=programmed['commit'],
                    software_sha256=hw.sha256(setup.AE / 'software/SHA256SUMS'),
                    scripts_sha256=hw.sha256(setup.AE / 'scripts/SHA256SUMS'), status='RUNNING')
        def save():
            (root / 'run.json').write_text(json.dumps(meta, indent=2) + '\n')
        save()
        try:
            with setup.prepare(root / 'setup', True, restore=True,
                               fid1=meta['commit'] == scaling.FID1) as (bar, buffers):
                os.sched_setaffinity(0, {31})  # Keep launcher and sampler away from the worker.
                with (root / 'completed.tsv').open('x', buffering=1) as log:
                    print('case_size\tstart_chicago\tseconds', file=log)
                    for i, row in enumerate(rows, 1):
                        print(f'[{i}/{len(rows)}] {label(row)}', flush=True)
                        start, stamp = time.monotonic(), hw.stamp()
                        result = run_one(root, bar, buffers, meta, row)
                        print(f'{label(row)}\t{stamp}\t{time.monotonic()-start:.3f}', file=log)
                        metric = 'ns_per_chase' if args.exp == '12a' else 'mops_s'
                        print(f"  PASS {result[metric]:.3f} {metric}, writes {result['accepted_writes']}", flush=True)
                setup.check_idle(bar)
                post = hw.snapshot(bar)
                hw.require_checks(hw.configuration_checks(post))
                (root / 'postflight.json').write_text(json.dumps(post, indent=2) + '\n')
            collect(root, args.exp)
            meta.update(status='PASS', end=hw.stamp())
        except BaseException as exc:
            meta.update(status='FAIL', error=str(exc), end=hw.stamp())
            raise
        finally:
            save()
    from figure import plot
    plot(root, args.exp)
    print(f'PASS {len(rows)} cases in {root}')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('exp', choices=SIZES)
    op = p.add_mutually_exclusive_group()
    op.add_argument('--plan', action='store_true')
    op.add_argument('--run', action='store_true')
    op.add_argument('--plot', type=Path, metavar='DIRECTORY')
    op.add_argument('--collect', type=Path, metavar='DIRECTORY')
    p.add_argument('--case', choices=CONFIGS)
    p.add_argument('--size-mib', type=int)
    p.add_argument('--receipt', type=Path, help='Programming receipt for this SPR4 image')
    p.add_argument('-o', '--output', type=Path, help='Output PNG with --plot')
    args = p.parse_args()
    if args.output and not args.plot:
        p.error('-o requires --plot')
    if args.size_mib is not None and args.size_mib not in SIZES[args.exp]:
        p.error(f'Available sizes in MiB are {SIZES[args.exp]}')
    if args.plot or args.collect:
        if args.case or args.size_mib or args.receipt:
            p.error('Use filters and receipts on new runs only')
        directory = args.plot or args.collect
        if args.collect:
            print(f'PASS {len(collect(directory, args.exp))} verified rows')
        else:
            from figure import plot
            plot(directory, args.exp, args.output)
        return
    rows = list(matrix(args.exp, args.case, args.size_mib))
    if not args.run:
        table(sys.stdout, rows, '\t')
        return
    signal.signal(signal.SIGTERM, hw.interrupt)
    signal.signal(signal.SIGHUP, hw.interrupt)
    run(args, rows)


if __name__ == '__main__':
    main()
