#!/usr/bin/env python3
"""CMD-P Figures 12–14 on SPR4. A leading count starts live measurements
unless --plan is set. With no arguments print the six-panel offline plan."""
import argparse
from collections import defaultdict
import csv
from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parent
AE = SCRIPTS.parent
RESULTS = AE / 'results'
sys.path[:0] = [str(AE / 'software/cmdp'), str(AE / 'software/evaluation')]

from cmdc_notify import notify
from run_cmdc import CAMPAIGN_LOCK, locks, require, results_dir, sha, table, write
import app_validate
import cmdp_host as hw
import cmdp_results
import scaling
import setup

GROUPS = {f'exp-{n}': (f'exp-{n}a', f'exp-{n}b') for n in (12, 13, 14)}
FIGURES = tuple(exp for pair in GROUPS.values() for exp in pair)
RECEIPT = AE / 'assets/cmdp/fid1.programmer.json'
FILTERS = ('--case', '--size-mib', '--dimension', '--dim', '--m', '--dataset',
           '--threads', '--merci-format', '--merci-passes', '--pilot')


def options():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
        usage='%(prog)s [N] [--experiment NAME] [--plan | --run | --replay SWEEP ...] [options]')
    argv = sys.argv[1:]
    count = int(argv.pop(0)) if argv and argv[0].isascii() and argv[0].isdigit() else None
    action = p.add_mutually_exclusive_group()
    action.add_argument('--plan', action='store_true', help='print a TSV plan without hardware access')
    action.add_argument('--run', action='store_true', help='measure on a prepared SPR4 as root')
    action.add_argument('--replay', nargs='+', type=Path, metavar='SWEEP',
                        help='validate complete saved sweeps and publish one panel offline')
    p.add_argument('--output-dir', type=Path, help='exact results root for raw campaigns, CSVs and plots (default: artifact/results)')
    p.add_argument('--iterations', '--repetitions', type=int, help='whole iterations, 1 to 99')
    p.add_argument('--experiment', choices=(*GROUPS, *FIGURES),
                   help='both panels or one panel with its run.sh filters, e.g. --m 48 --threads 4')
    p.add_argument('--no-pushover', action='store_true', help='disable live notifications')
    p.add_argument('--resume-campaign', type=Path, help='continue the same selection and boot with --run')
    o, extra = p.parse_known_args(argv)
    if count is not None and o.iterations is not None:
        p.error('specify only one iteration count')
    if o.replay and (o.experiment not in FIGURES or extra or o.iterations is not None or count is not None):
        p.error('use --experiment exp-12a (or another single panel) --replay SWEEP [SWEEP ...]')
    o.shortcut = count is not None and not o.plan
    o.run = o.run or o.shortcut
    o.iterations = count if count is not None else 1 if o.iterations is None else o.iterations
    if not 1 <= o.iterations <= 99:
        p.error('choose 1 to 99 iterations')
    if o.resume_campaign and not o.run:
        p.error('--resume-campaign requires a live run')
    if extra and o.experiment not in FIGURES:
        p.error('pass filters only with a single panel such as --experiment exp-14a')
    # An offline request must never forward a second action to a runner.
    for arg in extra:
        if arg.startswith('-') and arg not in FILTERS:
            p.error('unrecognized option ' + arg)
    return o, extra


def matrix(exp, filters=()):
    cmd = ['bash', str(SCRIPTS / exp / 'run.sh'), '--plan', *filters]
    data = subprocess.check_output(cmd, text=True)
    rows = list(csv.DictReader(io.StringIO(data), delimiter='\t'))
    require(rows and len(rows) == len({tuple(r.items()) for r in rows})
            and all(r['experiment'] == exp[4:] for r in rows), f'Invalid {exp} plan')
    return rows


def build(opts, extra):
    selected = GROUPS.get(opts.experiment, (opts.experiment,)) if opts.experiment else FIGURES
    matrices = {exp: matrix(exp, extra) for exp in selected}
    jobs, plan = [], []
    for i in range(1, opts.iterations + 1):
        for exp, rows in matrices.items():
            cmd = ['bash', str(SCRIPTS / exp / 'run.sh'), '--run', '--receipt', str(RECEIPT), *extra]
            jobs.append((exp, i, cmd, rows))
            for row in rows:
                entry = dict(experiment=exp, iteration=i)
                entry.update({k:v for k,v in row.items() if k != 'experiment'})
                plan.append(entry)
    return jobs, table(plan)


def preflight(jobs):
    hw.check_host()
    only_cxl = all(exp not in GROUPS['exp-12'] for exp, *_ in jobs)
    setup.topology(cxl_only=only_cxl)
    for name, expected in setup.modules(only_cxl).items():
        hw.require(setup.parameters(name) in (None, expected), f'Wrong {name} node or size')
    hashes = dict(entry.split('  ', 1)[::-1] for entry in (SCRIPTS/'SHA256SUMS').read_text().splitlines())
    for name in ('run_cmdp.py', 'run_cmdc.py'):
        require(sha(SCRIPTS / name) == hashes.get('./' + name), f'Script manifest mismatch at {name}')
    setup.verify_sources(cxl_only=only_cxl)
    receipt = scaling.programming(RECEIPT, [], app_validate.BUILD_A)
    require(receipt['commit'] == scaling.FID1, 'The launcher requires the bundled SPR4 FID1 image')
    manifests = {tree: sha(AE / tree / 'SHA256SUMS') for tree in ('scripts', 'software', 'assets')}
    datasets = {r['dataset'] for _, _, _, rows in jobs for r in rows if 'dataset' in r}
    if datasets:
        assets = AE / 'assets/cmdp'
        manifests['assets/cmdp'] = sha(assets / 'SHA256SUMS')
        for key in sorted(datasets):
            ref = app_validate.INPUTS[key]
            require((assets / ref['path']).is_file(), f'Missing {key} input under {assets}')
    # The individual runners check the complete source hashes, actual input
    # hashes, placement, frequency and the live FPGA under the hardware locks.
    return dict(boot=setup.BOOT.read_text().strip(), kernel=os.uname().release,
                cmdline=Path('/proc/cmdline').read_text().strip(), manifests=manifests,
                commit=receipt['commit'], receipt_sha256=sha(RECEIPT),
                commands=[cmd for _, _, cmd, _ in jobs])


def stamp():
    return datetime.now(ZoneInfo('America/Chicago')).strftime('%Y%m%dT%H%M%S%z')


def campaign(opts, plan, config):
    results = results_dir(opts, RESULTS)
    if opts.resume_campaign:
        root = opts.resume_campaign.resolve(strict=True)
        require(root.parent == results and root.name.startswith('cmdp-rerun-'),
                'Expected a CMD-P campaign under the selected --output-dir')
        require((root / 'plan.tsv').read_text() == plan and
                json.loads((root / 'config.json').read_text()) == config,
                'Campaign selection, boot, image, inputs or scripts changed')
    else:
        results.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix='cmdp-rerun-' + stamp() + '-', dir=results))
        root.chmod(0o755)
        write(root / 'config.json', json.dumps(config, indent=2) + '\n')
        write(root / 'plan.tsv', plan)
    print(f'Campaign {root}', flush=True)
    return root


def measure(group, cmd, log):
    prior = set(group.glob('sweep-*'))
    attempt = len(list(group.glob('attempt-*.log'))) + 1
    path = group / f'attempt-{attempt:02d}-{stamp()}.log'
    log(f'Starting {group.parent.name}/{group.name}, log {path.name}')
    env = dict(os.environ, CMD_AE_RESULTS=str(group.parent),
               CMD_AE_OUTPUT_DIR=str(group.parents[2]), PYTHONDONTWRITEBYTECODE='1',
               PYTHONUNBUFFERED='1')
    with path.open('x') as stream:
        subprocess.run(cmd, cwd=AE, env=env, stdin=subprocess.DEVNULL,
                       stdout=stream, stderr=subprocess.STDOUT, check=True)
    new = set(group.glob('sweep-*')) - prior
    require(len(new) == 1, f'Expected one new sweep in {group}')
    return new.pop()


def execute(opts, jobs, plan, ping=None, publish=True):
    config = dict(preflight(jobs), iterations=opts.iterations)
    root = campaign(opts, plan, config)
    total = sum(len(rows) for _, _, _, rows in jobs)
    done, status, context = 0, 1, 'initialization'
    combined = defaultdict(list)
    sweeps = defaultdict(list)

    def log(message):
        line = f'{hw.stamp()} {message}'
        print(line, flush=True)
        with (root / 'progress.log').open('a') as stream:
            print(line, file=stream)

    def alert(event, message):
        if ping:
            result = ping(event, root.name + '\n' + message)
            log(f'Pushover {event}: {result}')

    try:
        write(root / 'exit_status', 'running\n')
        log(f'Starting {len(jobs)} sweeps, {total} cases')
        alert('Resuming' if opts.resume_campaign else 'Started',
              f'{total} cases in {len(jobs)} sweeps. First panel {jobs[0][0]}.')
        for index, (exp, iteration, cmd, rows) in enumerate(jobs):
            context = f'iteration-{iteration}/{exp}'
            group = root / context
            group.mkdir(parents=True, exist_ok=True)
            checkpoint = group / 'completed.json'
            resumed = checkpoint.exists()
            if resumed:
                name = json.loads(checkpoint.read_text())['sweep']
                require(name.startswith('sweep-') and Path(name).name == name, 'Invalid sweep name')
                sweep = group / name
            else:
                if (root / 'STOP').exists():
                    status = 75
                    log(f'Paused before {context}')
                    alert('Paused', f'{done}/{total} validated. Next panel {context}.')
                    return status
                require(setup.BOOT.read_text().strip() == config['boot'] and
                        all(sha(AE / tree / 'SHA256SUMS') == digest for tree, digest in config['manifests'].items())
                        and sha(RECEIPT) == config['receipt_sha256'], 'Boot, package manifests or receipt changed')
                sweep = measure(group, cmd, log)
            data = cmdp_results.validate(sweep, exp, rows, config)
            if not resumed:
                entry = dict(sweep=sweep.name, cases=len(rows), finished=hw.stamp(),
                             sha256=cmdp_results.digests(sweep))
                write(checkpoint, json.dumps(entry, indent=2) + '\n')
            log(('Revalidated ' if resumed else 'Validated ') + str(sweep.relative_to(root)))
            dest = root / 'combined' / exp
            dest.mkdir(parents=True, exist_ok=True)
            for name, records in data.items():
                combined[exp, name].extend(dict(r, iteration=iteration, sweep=str(sweep.relative_to(root)))
                                           for r in records)
                write(dest / name, table(combined[exp, name], ','))
            sweeps[exp].append(sweep)
            done += len(rows)
            if publish and iteration == opts.iterations:
                context = f'publishing {exp}'
                publish_panel(exp, sweeps[exp], root.parent, 'measured')
                log(f'Published {exp} under {root.parent}')
            if not resumed and index + 1 < len(jobs):
                alert('Figure complete', f'{exp} passed. {done}/{total} validated. Next panel {jobs[index+1][0]}.')
        log(f'Complete. Validated {done} cases.')
        alert('Complete', f'All {done}/{total} cases passed.')
        status = 0
        return status
    except BaseException as exc:
        log(f'Stopped during {context}. {exc}')
        alert('Stopped', f'{done}/{total} validated. Check {context} and progress.log ({type(exc).__name__}).')
        raise
    finally:
        write(root / 'exit_status', f'{status}\n')


def publish_panel(exp, sweeps, results, origin):
    paths = [path.resolve(strict=True) for path in sweeps]
    require(len(set(paths)) == len(paths), 'Duplicate sweep path')
    require(not any(results == p or p in results.parents for p in paths),
            'Choose an output directory outside the source sweeps')
    expected = matrix(exp)
    runs = [cmdp_results.validate(path, exp, expected) for path in paths]
    cmdp_results.export(exp, paths, runs, expected, results, origin)


def main():
    opts, extra = options()
    if opts.replay:
        publish_panel(opts.experiment, opts.replay, results_dir(opts, RESULTS), 'replay')
        return 0
    if not opts.run:
        _, plan = build(opts, extra)
        sys.stdout.write(plan)
        return 0
    if opts.shortcut and os.geteuid() != 0:
        os.execvp('sudo', ['sudo', '--', 'python3', '-u', '-B', str(SCRIPTS / 'run_cmdp.py'), *sys.argv[1:]])
    require(os.geteuid() == 0, 'Use sudo for --run on a prepared SPR4')
    started = False

    def report(event, message):
        nonlocal started
        started = True
        return notify(event, message, project='CMD-P')

    try:
        jobs, plan = build(opts, extra)
        with locks(CAMPAIGN_LOCK):
            return execute(opts, jobs, plan, None if opts.no_pushover else report, publish=not extra)
    except BaseException as exc:
        if not opts.no_pushover and not started:
            result = report('Launch failed', f'Check the CMD-P terminal before retrying ({type(exc).__name__}).')
            print('Pushover launch failure:', result, file=sys.stderr)
        raise


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
