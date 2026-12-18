#!/usr/bin/env python3
"""Build and run the LLVM HNSW and MERCI variants of CMD-P Figures 13 and 14."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from run_cmdc import CAMPAIGN_LOCK, locks, require, results_dir, sha, table, write
from run_cmdp import AE, SCRIPTS, RECEIPT, preflight, stamp
import app_runner as app
import app_validate as av
import cmdp_host as hw
import cmdp_results as results
import scaling
import setup
sys.path.insert(0, str(AE / 'software'))
from cmdp_llvm import offline, session

SOURCE = AE / 'software/cmdp_llvm'
DEFAULT = AE / 'results/cmdp-llvm'
GROUPS = {f'exp-{n}': (f'exp-{n}a', f'exp-{n}b') for n in (13, 14)}
PANELS = sum(GROUPS.values(), ())


def options(args):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('iterations', nargs='?', type=int, help='Run N iterations. Without N, preview the plan.')
    p.add_argument('--experiment', choices=(*GROUPS, *PANELS), help='Default is all four panels')
    p.add_argument('--output-dir', type=Path, help='Exact results folder (default ../results/cmdp-llvm)')
    op = p.add_mutually_exclusive_group()
    op.add_argument('--plan', action='store_true', help='Print TSV only')
    op.add_argument('--offline', action='store_true', help='Build and compare packet traces in DRAM')
    op.add_argument('--run', action='store_true', help='Run on SPR4 (also implied by a positional count)')
    op.add_argument('--replay', nargs='+', type=Path, metavar='SWEEP', help='Validate and plot one full panel')
    p.add_argument('--resume-campaign', type=Path, help='Resume the identical plan on the same boot')
    p.add_argument('--no-pushover', action='store_true', help='Compatibility option. Notifications are off.')
    p.add_argument('--case', choices=('none', 'hwpf', 'swpf', 'hw+sw', 'cmd-p'))
    p.add_argument('--dimension', '--dim', type=int, choices=av.DIMS)
    p.add_argument('--m', type=int, choices=av.DEGREES)
    p.add_argument('--threads', nargs='+', type=int, choices=scaling.THREADS)
    p.add_argument('--dataset', choices=av.DATASETS)
    o = p.parse_args(args)
    if o.iterations is not None and o.iterations < 1:
        p.error('Provide a positive iteration count')
    if o.replay and (o.experiment not in PANELS or o.iterations is not None):
        p.error('Replay needs a single --experiment panel and one sweep path per iteration')
    if o.offline and o.iterations not in (None, 1):
        p.error('Offline validation checks each specialization once')
    o.live = not (o.plan or o.offline or o.replay) and bool(o.iterations or o.run)
    if o.resume_campaign and not o.live:
        p.error('Provide the original iteration count to resume')
    o.iterations = o.iterations or 1
    o.filters = {k: getattr(o, k) for k in ('case','dimension','m','threads','dataset') if getattr(o,k)}
    if o.filters:
        allowed = {'exp-13a': {'dimension','m'}, 'exp-13b': {'dataset'},
                   'exp-14a': {'threads','m'}, 'exp-14b': {'threads','dataset'}}
        if o.replay or o.experiment not in allowed or not o.filters.keys() <= allowed[o.experiment] | {'case'}:
            p.error('Filters require a single compatible panel. Replay uses a complete panel.')
    return o


def build_plan(opts):
    panels = GROUPS.get(opts.experiment, (opts.experiment,)) if opts.experiment else PANELS
    matrices = {exp: list(av.matrix(exp[4:], **opts.filters)) for exp in panels}
    require(all(matrices.values()), 'Empty matrix. Check the requested filters.')
    jobs = [(exp, i, [], rows) for i in range(1, opts.iterations + 1) for exp, rows in matrices.items()]
    return jobs, table([dict(r, experiment=exp, iteration=i, backend='llvm')
                        for exp, i, _, rows in jobs for r in rows])


def load(path):
    return json.loads(path.read_text())


def save(path, data):
    write(path, json.dumps(data, indent=2) + '\n')


def sources():
    setup.verify_sources(cxl_only=True, llvm=True)


def compile_worker(root):
    build = root/'build'
    build.mkdir()
    print(f'Building LLVM 14 workers and running compiler regressions in {build}', flush=True)
    with (root/'build.log').open('w') as log:
        subprocess.run(['bash', SOURCE/'build.sh', build], cwd=AE, stdout=log,
                       stderr=subprocess.STDOUT, check=True)
    return build


def worker_files(build):
    return {file:sha(build/file) for file in ('device', 'device.proof', 'device.asm', 'capture',
                                              'reference', 'libcmdp_flush.so', 'plugin/CmdPPass.so')}


def stage_module(build):
    rel = f'./kernel-helpers/{os.uname().release}/cmdp/buff_test.ko'
    manifest = (AE/'software/SHA256SUMS').read_text().splitlines()
    expected, = [s.split('  ')[0] for s in manifest if s.endswith('  ' + rel)]
    dest = build/'kmod'/os.uname().release/'buff_test.ko'
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        shutil.copyfile(AE/'software'/rel, dest)
    require(sha(dest) == expected, 'Wrong CMD-P buffer module')


def check_sweep(path, exp, rows, config=None):
    meta = load(path/'run.json')
    require(meta.get('backend') == 'llvm' and meta['commit'] == scaling.FID1,
            'Expected a FID1 LLVM capture')
    require(meta['proof_sha256'] == sha(path/'device.proof') and
            not load(path/'cpu-restore.json')['errors'], 'Proof or CPU restoration mismatch')
    if config:
        require(meta['binary'] == config['worker']['device'] and
                meta['proof_sha256'] == config['worker']['device.proof'], 'Wrong LLVM build')
    for r in rows:
        offline.verify_log((path/'raw'/app.label(r)/'bench.log').read_text(), r, live=True)
    matrix = [{k:str(v) for k,v in r.items()} for r in rows]
    return results.validate(path, exp, matrix, config)


def output(opts, jobs):
    folder = results_dir(opts, DEFAULT)
    for exp, *_ in jobs:
        data = folder / (exp + '-data')
        if data.exists():
            require((data/'latest/source.json').is_file() and
                    load(data/'latest/source.json').get('backend') == 'llvm',
                    f'Choose a separate LLVM output folder. Found other data at {data}')
    return folder


def measure(group, exp, rows, filters, config, log):
    complete = group/'completed.json'
    if complete.exists():
        return group/load(complete)['sweep']
    panel = exp[4:]
    sweep = setup.new_dir(group)
    log(f'{exp} at {sweep}')
    write(sweep/'matrix.tsv', table(rows))
    shutil.copyfile(setup.BUILD/'device.proof', sweep/'device.proof')
    meta = dict(experiment=panel, filters=filters, backend='llvm', boot=config['boot'],
                kernel=config['kernel'], command_line=config['cmdline'], host=os.uname().nodename,
                commit=config['commit'], programming=scaling.programming(RECEIPT, rows, av.BUILD_A),
                binary=config['worker']['device'], proof_sha256=config['worker']['device.proof'],
                start=hw.stamp(), scripts_sha256=config['manifests']['scripts'],
                software_sha256=config['manifests']['software'], status='RUNNING')
    if panel in av.MODES:
        meta['figure13_version'] = 2
    save(sweep/'run.json', meta)
    try:
        with session.device_session(sweep, setup, hw, scaling) as (bar, buffers):
            with (sweep/'completed.tsv').open('x', buffering=1) as done:
                print('case_input\tstart_chicago\tseconds', file=done)
                for n, row in enumerate(rows, 1):
                    require(not (group.parents[1]/'STOP').exists(), 'STOP requested between cases')
                    label = app.label(row)
                    checkpoint = group / (label + '.json')
                    folder = sweep/'raw'/label
                    if checkpoint.exists():
                        old = load(checkpoint)
                        prev = group/old['sweep']/'raw'/label
                        info = load(prev/'counters.json')
                        require(results.digests(prev) == old['sha256'] and info['buffers'] == buffers and
                                all(info[k] == meta[k] for k in ('boot','binary','commit')), 'Changed checkpoint')
                        result, _ = av.read_case(prev, row)
                        require(load(prev/'result.json') == result, 'Changed case result')
                        shutil.copytree(prev, folder)
                        start, seconds = old['start'], old['seconds']
                    else:
                        log(f'{panel} [{n}/{len(rows)}] {label}')
                        start, t0 = hw.stamp(), time.monotonic()
                        result = app.run_one(sweep, bar, buffers, meta, row)
                        seconds = round(time.monotonic()-t0, 3)
                    offline.verify_log((folder/'bench.log').read_text(), row, live=True)
                    if not checkpoint.exists():
                        save(checkpoint, dict(sweep=sweep.name, sha256=results.digests(folder),
                                              start=start, seconds=seconds))
                    print(label, start, seconds, sep='\t', file=done)
                    metric = 'us_per_query' if row['m'] else 'seconds'
                    log(f"PASS {label} {result[metric]:.6f} {metric}, writes {result['accepted_writes']}")
        av.collect(sweep, panel, finishing=True)
        meta.update(status='PASS', end=hw.stamp())
    except BaseException as exc:
        meta.update(status='FAIL', error=str(exc), end=hw.stamp())
        raise
    finally:
        save(sweep/'run.json', meta)
    save(complete, dict(sweep=sweep.name, cases=len(rows), sha256=results.digests(sweep)))
    return sweep


def fresh(dest, tag, plan):
    dest.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f'cmdp-llvm-{tag}-{stamp()}-', dir=dest))
    root.chmod(0o755)
    print('Campaign', root, flush=True)
    write(root/'plan.tsv', plan)
    return root


def execute(opts, jobs, plan, dest):
    config = preflight(jobs)
    if opts.resume_campaign:
        root = opts.resume_campaign.resolve(strict=True)
        require(root.parent == dest and root.name.startswith('cmdp-llvm-live-') and
                (root/'plan.tsv').read_text() == plan, 'Use the original output directory and arguments')
        build = root/'build'
        config['worker'] = worker_files(build)
        require(load(root/'config.json') == config, 'Changed boot, scripts, hardware or worker')
    else:
        root = fresh(dest, 'live', plan)
        build = compile_worker(root)
        config['worker'] = worker_files(build)
        save(root/'config.json', config)
    def log(line):
        text = hw.stamp() + ' ' + line
        print(text, flush=True)
        with (root/'progress.log').open('a') as stream:
            print(text, file=stream)
    status = 1
    write(root/'exit_status', 'RUNNING\n')
    try:
        log(f"LLVM worker {config['worker']['device']} in {root}")
        stage_module(build)
        # This process only. Reuse the AE's locked host setup, sampling and raw validation.
        app.BINARY, setup.BUILD = build/'device', build
        sweeps, runs = {}, {}
        for exp, i, _, rows in jobs:
            require(worker_files(build) == config['worker'], 'LLVM build changed')
            group = root/f'iteration-{i}'/exp
            path = measure(group, exp, rows, opts.filters, config, log)
            run = check_sweep(path, exp, rows, config)
            sweeps.setdefault(exp, []).append(path)
            runs.setdefault(exp, []).append(run)
            log(f'Validated {exp} iteration {i} ({len(rows)} cases)')
            if i == opts.iterations and not opts.filters:
                results.export(exp, sweeps[exp], runs[exp], rows, dest, 'llvm-measured')
                log(f'Published {exp}')
        log(f'Complete. Validated {sum(len(job[3]) for job in jobs)} cases.')
        status = 0
    except BaseException as exc:
        log(f'Stopped. {exc}')
        raise
    finally:
        write(root/'exit_status', f'{status}\n')


def main(args):
    opts = options(args)
    jobs, plan = build_plan(opts)
    if not (opts.live or opts.offline or opts.replay):
        sys.stdout.write(plan)
        return
    dest = output(opts, jobs)
    if opts.replay:
        paths = [p.resolve(strict=True) for p in opts.replay]
        require(len(set(paths)) == len(paths) and not any(dest.is_relative_to(p) for p in paths),
                'Use distinct sweeps and an independent output directory')
        exp, _, _, rows = jobs[0]
        runs = [check_sweep(path, exp, rows) for path in paths]
        results.export(exp, paths, runs, rows, dest, 'llvm-replay')
        return
    sources()
    if opts.offline:
        root = fresh(dest, 'offline', plan)
        offline.run(root/'offline', compile_worker(root), [r for *_,rows in jobs for r in rows])
        return
    if os.geteuid() != 0:
        os.execvp('sudo', ['sudo', '--', 'python3', '-Bu', str(Path(__file__).resolve()), *args])
    with locks(CAMPAIGN_LOCK):
        execute(opts, jobs, plan, dest)


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
