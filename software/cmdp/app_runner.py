"""Plan, run or revalidate the CMD-P application experiments."""
import argparse
import csv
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
from runner import WATCH, measure, restore_offset
from app_validate import (BUILD_A, DATASETS, DEGREES, DIMS, INPUTS, MODES,
                          collect, label, matrix, read_case, table)

BINARY = setup.BUILD / 'cmdp_apps'
ASSETS = setup.AE / 'assets/cmdp'


def restore_feature_table(bar, before):
    # CSR 105 bit 0 is writable. The signature in bits 63:32 is read-only.
    # reg_write verifies the full readback, so pass the saved signature too.
    hw.require(before[105] == scaling.SIGNATURE, 'Expected saved VA format')
    for reg in (105, 106, 107):
        if hw.reg_read(bar, reg) != before[reg]:
            hw.reg_write(bar, reg, before[reg])
        hw.require(hw.reg_read(bar, reg) == before[reg], 'FID1 restore failed')


def run_one(root, bar, buffers, meta, row):
    multi = row['experiment'] in scaling.EXPERIMENTS
    fid_image = meta['commit'] == scaling.FID1
    folder = root / 'raw' / label(row)
    ref = INPUTS[row['dataset']]
    data = ASSETS / ref['path']
    digest = hw.sha256(data)
    hw.require(digest == ref['sha256'], f'Unexpected input at {data}')
    record = hw.Evidence(folder)
    setup.check_idle(bar)
    hw.require(setup.placement(cxl_only=True) == buffers, 'Buffer placement changed')
    regs = (10, 15, 16, 17, 18, 60, 61, 62, 63, 64, 66, 68,
            *range(69, 108 if fid_image else 105 if meta['commit'] == BUILD_A else 96))
    def snapshot():
        return {i:hw.reg_read(bar, i) for i in regs}
    before = snapshot()
    if fid_image:
        hw.require(before[105] == scaling.SIGNATURE, 'Expected the idle FID1 image in VA mode')
    hw.require((before[10], before[15], before[16], before[64]) ==
               (buffers['source_pa'], 0, hw.BUFFER_BYTES, buffers['hint_pa'] + 4096),
               'Physical guard or doorbell changed')
    # The sampler stays on CPU 31. The child starts on the first worker
    # CPU and each worker binds itself before entering the timing gate.
    command = ['numactl', '--all', f"--physcpubind={row['cpu']}", '--membind=0', str(BINARY), row['experiment'],
               row['case'], str(buffers['source_pa']), str(data), str(folder/'answers.bin'),
               str(row['dimension']), str(row['m'])]
    command += scaling.worker_options(row)
    observe = dict(interval=0.05, cpus=tuple(range(row['threads'])) if multi else (row['cpu'],),
                   watch_regs=WATCH + ((105,106,107) if fid_image else ()))
    info = dict(command=command, row=row, boot=meta['boot'], binary=meta['binary'], input_sha256=digest,
                commit=meta['commit'], buffers=buffers, before=before, start=hw.stamp(),
                prefetch_before=setup.prefetch(bool(row['hwpf'])), clock_before=hw.require_core_clock())
    record.save('counters.json', info)
    try:
        info['rc'] = measure(bar, folder, command, timeout=1200, filename='bench.log', **observe)
    finally:
        try:
            hw.reg_write(bar, 60, 0)
            hw.wait_quiet(bar)
            setup.check_idle(bar)
            if fid_image:
                # The worker may have exited early. Keep its mapping stable
                # until admission is off and all outstanding work has drained.
                restore_feature_table(bar, before)
            try:
                info.update(after=snapshot(), end=hw.stamp(), end_boot=setup.BOOT.read_text().strip(),
                            prefetch_after=setup.prefetch_values(), clock_after=hw.require_core_clock())
                record.save('counters.json', info)
            finally:
                if row['cmdp']:
                    restore_offset(bar, before)
                    hw.require(all(hw.reg_read(bar, reg) == before[reg] for reg in (17,66)),
                               'ATC restore readback failed')
        finally:
            setup.prefetch(False)
    hw.require(info['rc'] == 0, f"Worker failed. See {folder / 'errors.log'}")
    result, _ = read_case(folder, row)
    record.save('result.json', result)
    return result


def run(exp, filters, receipt, rows):
    multi = exp in scaling.EXPERIMENTS
    programmed = scaling.programming(receipt, rows, BUILD_A)
    with setup.exclusive(cxl_only=True):
        setup.build(cxl_only=True)
        subprocess.run(['bash', setup.AE/'scripts/setup/cmdp/build-cmdp-apps.sh'], check=True)
        root = setup.sweep_dir(exp)
        print(root, flush=True)
        with (root/'matrix.tsv').open('x') as stream:
            table(stream, rows, '\t')
        meta = dict(experiment=exp, filters=filters, boot=setup.BOOT.read_text().strip(),
                    kernel=os.uname().release, host=os.uname().nodename,
                    command_line=Path('/proc/cmdline').read_text(), binary=hw.sha256(BINARY),
                    start=hw.stamp(), programming=programmed, commit=programmed['commit'],
                    software_sha256=hw.sha256(setup.AE / 'software/SHA256SUMS'),
                    scripts_sha256=hw.sha256(setup.AE/'scripts/SHA256SUMS'), status='RUNNING')
        if not multi:
            meta['figure13_version'] = 2
        def save():
            (root/'run.json').write_text(json.dumps(meta, indent=2) + '\n')
        save()
        try:
            with setup.prepare(root/'setup', True, restore=True, cxl_only=True,
                               fid1=meta['commit'] == scaling.FID1) as (bar, buffers):
                os.sched_setaffinity(0, {31})  # Worker rebinds with numactl.
                with (root/'completed.tsv').open('x', buffering=1) as log:
                    print('case_input\tstart_chicago\tseconds', file=log)
                    for i, row in enumerate(rows, 1):
                        print(f'[{i}/{len(rows)}] {label(row)}', flush=True)
                        start, stamp = time.monotonic(), hw.stamp()
                        result = run_one(root, bar, buffers, meta, row)
                        print(f'{label(row)}\t{stamp}\t{time.monotonic()-start:.3f}', file=log)
                        metric = 'us_per_query' if row['m'] else 'seconds'
                        print(f"  PASS {result[metric]:.6f} {metric}, writes {result['accepted_writes']}", flush=True)
                setup.check_idle(bar)
                post = hw.snapshot(bar)
                hw.require_checks(hw.configuration_checks(post))
                (root/'postflight.json').write_text(json.dumps(post, indent=2) + '\n')
            collect(root, exp, finishing=True)
            meta.update(status='PASS', end=hw.stamp())
        except BaseException as exc:
            meta.update(status='FAIL', error=str(exc), end=hw.stamp())
            raise
        finally:
            save()
    from app_figure import plot
    plot(root, exp)
    print(f'PASS {len(rows)} cases in {root}')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('exp', choices=(*MODES, *scaling.EXPERIMENTS))
    exp = sys.argv[1] if len(sys.argv) > 1 else None
    multi = exp in scaling.EXPERIMENTS
    panel = scaling.PANELS.get(exp)
    op = p.add_mutually_exclusive_group()
    op.add_argument('--plan', action='store_true')
    op.add_argument('--run', action='store_true')
    op.add_argument('--plot', type=Path, metavar='DIRECTORY')
    op.add_argument('--collect', type=Path, metavar='DIRECTORY')
    if panel or exp in MODES:
        op.add_argument('--reference', type=Path, metavar='ASSETS',
                        help='Plot an archived panel from an external directory containing reference/ and SHA256SUMS')
    if multi:
        if not panel:
            p.add_argument('--app', choices=tuple(scaling.MODES))
        p.add_argument('--case', choices=scaling.MODES.get(panel, ('none','hw+sw','hwpf','cmd-p')),
                       help='Include the matching no-prefetch baseline')
        p.add_argument('--threads', nargs='+', type=int, choices=scaling.THREADS)
        if panel != 'hnsw':
            p.add_argument('--merci-format', choices=('fid1','va','both'))
            p.add_argument('--merci-passes', type=int, choices=(1,10))
        pilot = {'hnsw':'M32', 'merci':'Kitchen', None:'M32 and Kitchen'}[panel]
        p.add_argument('--pilot', action='store_true', help=pilot + ', one pass per case')
    else:
        p.add_argument('--case', choices=MODES.get(exp))
        if exp == '13b':
            p.add_argument('--merci-format', choices=('fid1','va'))
            p.add_argument('--merci-passes', type=int, choices=(1,10))
        else:
            p.add_argument('--dimension', '--dim', type=int, choices=DIMS)
    if panel != 'merci' and exp != '13b':
        p.add_argument('--m', type=int, choices=scaling.DEGREES if panel else DEGREES)
    if panel != 'hnsw' and exp != '13a':
        p.add_argument('--dataset', choices=DATASETS)
    p.add_argument('--receipt', type=Path, help='Programming receipt for the installed SPR4 image')
    p.add_argument('-o', '--output', type=Path, help='Destination for the plot PNG')
    args = p.parse_args()
    keys = ('case', 'm', 'dataset')
    keys += ('app','threads','merci_format','merci_passes','pilot') if multi else ('dimension',)
    if exp == '13b':
        keys += ('merci_format','merci_passes')
    filters = {key:getattr(args, key) for key in keys if getattr(args, key, None) is not None}
    reference = getattr(args, 'reference', False)
    if args.output and not (args.plot or reference):
        p.error('-o requires a plot')
    if args.plot or args.collect or reference:
        if any(filters.values()) or args.receipt:
            p.error('Use filters and receipts on new runs only')
        if reference:
            from app_figure import plot_reference
            try:
                plot_reference(args.exp, reference, args.output)
            except (hw.SetupError, OSError, ValueError, KeyError, csv.Error) as exc:
                p.error(str(exc))
        elif args.collect:
            print(f'PASS {len(collect(args.collect, args.exp))} verified rows')
        else:
            from app_figure import plot
            plot(args.plot, args.exp, args.output)
        return
    if exp == '13b':
        filters.setdefault('merci_format', 'fid1')
        filters.setdefault('merci_passes', 1)
    if multi and panel != 'hnsw':
        filters.setdefault('merci_format', 'fid1')
        filters.setdefault('merci_passes', 1 if args.pilot or panel == 'merci' else 10)
    try:
        rows = list(matrix(args.exp, **filters))
    except ValueError as e:
        p.error(str(e))
    if not rows:
        p.error('No compatible cases for these filters')
    if not args.run:
        table(sys.stdout, rows, '\t')
        return
    signal.signal(signal.SIGTERM, hw.interrupt)
    signal.signal(signal.SIGHUP, hw.interrupt)
    run(args.exp, filters, args.receipt, rows)


if __name__ == '__main__':
    main()
