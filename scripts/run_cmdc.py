#!/usr/bin/env python3
"""CMD-C. A leading iteration count starts measurements. Without a count or
--run, print an offline plan. The default SNC-2 pass includes all six figures."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parent
AE = SCRIPTS.parent
sys.path.insert(0, str(AE / 'software/evaluation'))
from cmdc_notify import notify
RESULTS = AE / 'results'
RELEASE = '6.11.0-mig-offload-no-dbg-snc-type2-ab'
# The final GUPS profile uses the same SNC-2 boot as the database and graph figures.
GUPS = 'exp-10d'
FIGURES = ('exp-9', 'exp-10a', 'exp-10b', 'exp-10c', GUPS, 'exp-11')
CAMPAIGN_LOCK = 'hpca2027-cmd-ae-rerun'
SELECTOR = Path('/proc/type2_migrate_opts')
BOOT = Path('/proc/sys/kernel/random/boot_id')
OUTPUTS = {
    'exp-9': ('faults.csv', 'latency.csv'),
    'exp-10a': ('p99_99.csv',),
    'exp-10b': ('p99_99.csv',),
    'exp-10c': ('migration_per_page.csv',),
    GUPS: ('summary.csv', 'peak_qps.csv', 'per_second.csv'),
    'exp-11': ('summary.csv',),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def results_dir(opts, default):
    # Resolve relative to the launch directory before any child changes cwd.
    path = (opts.output_dir or default).resolve()
    require(path != Path(path.anchor) and path != AE and
            not any(path.is_relative_to(AE / name) for name in ('scripts','software','assets','kernel','hardware','rtl','.git','build')),
            'choose a dedicated output folder outside the artifact sources')
    require(not path.exists() or path.is_dir(), f'Expected a results directory at {path}')
    return path


def stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, text):
    draft = path.with_name(path.name + '.tmp')
    draft.write_text(text)
    draft.replace(path)


def table(rows, delimiter='\t'):
    buf = io.StringIO()
    fields = list(dict.fromkeys(k for row in rows for k in row))
    out = csv.DictWriter(buf, fieldnames=fields, delimiter=delimiter, lineterminator='\n')
    out.writeheader()
    out.writerows(rows)
    return buf.getvalue()


def options():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    argv = sys.argv[1:]
    # Read the leading count separately. A positional argparse parameter would
    # also consume values of filters that belong to the individual runners.
    count = int(argv.pop(0)) if argv and argv[0].isascii() and argv[0].isdecimal() else None
    parser.usage = '%(prog)s [N] [--experiment NAME] [--plan | --run | --replay SWEEP ...] [options]'
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--plan', action='store_true', help='print a TSV matrix, the default')
    action.add_argument('--run', action='store_true', help='start measurements as root')
    action.add_argument('--replay', type=Path, nargs='+', metavar='SWEEP',
                        help='publish validated saved sweeps for one experiment without hardware access')
    parser.add_argument('--output-dir', type=Path, help='exact results root for raw campaigns, CSVs and plots (default: artifact/results)')
    parser.add_argument('--period-s', type=int, choices=(7,8,11), help='standalone 10d interval (default 7 on SNC-2)')
    topo = parser.add_mutually_exclusive_group()
    topo.add_argument('--snc2', action='store_true', default=None, help='SNC-2 with CXL node 2 (default)')
    topo.add_argument('--snc-off', dest='snc2', action='store_false', help='standalone legacy GUPS profile')
    parser.add_argument('--no-pushover', action='store_true',
                        help='disable optional Pushover notifications for this invocation')
    parser.add_argument('--iterations', '--repetitions', type=int, help='passes per selection (default 1)')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--experiment', choices=FIGURES, help='run one folder with its own filters')
    scope.add_argument('--figures-only', action='store_true', help='legacy five-figure pass without GUPS')
    parser.add_argument('--type2-mask', choices=['0','3'], default='3',
                        help='mode 82 defaults to 3 (A+B)')
    parser.add_argument('--resume-campaign', type=Path, help='with --run and the same selection on the same boot')
    parser.add_argument('--shared-reset-confirmed', action='store_true',
                        help='only for the first setup after a confirmed fresh shared reset')
    opts, extra = parser.parse_known_args(argv)
    if count is not None and (opts.iterations is not None or opts.replay):
        parser.error('choose one iteration count or --replay')
    opts.iterations = count if count is not None else 1 if opts.iterations is None else opts.iterations
    opts.shortcut = count is not None and not opts.plan
    opts.run = opts.run or opts.shortcut
    if opts.period_s is not None and (opts.experiment != GUPS or opts.replay):
        parser.error('--period-s is for live or planned exp-10d runs. Replay reads the captured interval.')
    if opts.snc2 is False and opts.experiment != GUPS:
        parser.error('--snc-off is only available for standalone exp-10d')
    if opts.experiment == GUPS and not opts.replay:
        opts.snc2 = opts.snc2 is not False
        opts.period_s = opts.period_s or (7 if opts.snc2 else 11)
    if opts.replay and (not opts.experiment or extra or opts.shared_reset_confirmed or
                        '--iterations' in argv or '--repetitions' in argv or opts.iterations != 1):
        parser.error('use --experiment NAME --replay SWEEP [SWEEP ...] with complete sweeps')
    if opts.shared_reset_confirmed and not opts.run:
        parser.error('reset confirmation is only for an initial hardware run')
    if not 1 <= opts.iterations <= 99:
        parser.error('choose 1 to 99 iterations')
    if opts.resume_campaign and (not opts.run or opts.shared_reset_confirmed):
        parser.error('resume requires --run and cannot assert a new reset')
    if extra and not opts.experiment:
        parser.error('case filters require --experiment')
    if opts.experiment == GUPS:
        if extra or opts.type2_mask != '3':
            parser.error('exp-10d uses its two-pass matrix and mask 3')
        if opts.resume_campaign and opts.iterations != 1:
            parser.error('resume one GUPS sweep at a time')
    # Never let an unrecognized action reach a child during offline planning.
    for arg in extra:
        if arg.startswith('-') and arg not in ('--case','--policy','--workload','--batch','--benchmark',
                '--backend','--db','--no-trace'):
            parser.error('unrecognized option ' + arg)
    return opts, extra


def build(opts, extra):
    selected = (opts.experiment,) if opts.experiment else FIGURES
    if opts.figures_only or opts.type2_mask == '0':
        selected = tuple(exp for exp in selected if exp != GUPS)
    jobs = [(exp, i, ['bash', str(SCRIPTS/exp/'run.sh'), '--single-sweep',
                      *(['--snc2','--period-s','7'] if exp == GUPS else extra)])
            for i in range(1, opts.iterations + 1) for exp in selected]
    rows = []
    planned = []
    matrices = {}
    for exp, iteration, cmd in jobs:
        if exp not in matrices:
            raw = subprocess.check_output([*cmd, '--plan'], text=True)
            matrices[exp] = list(csv.DictReader(io.StringIO(raw), delimiter='\t'))
        matrix = matrices[exp]
        require(matrix and len(matrix) == len({tuple(r.items()) for r in matrix}), f'{exp} empty or duplicate plan')
        planned.append((exp, iteration, cmd, matrix))
        for row in matrix:
            item = dict(experiment=exp, iteration=str(iteration))
            item.update({k:v for k,v in row.items() if k != 'iteration'})
            item['type2_mask'] = opts.type2_mask if row['mode']=='82' else '0'
            if exp == GUPS:
                item.update(topology='snc2', manager_core='31', manager_cpu_node='1',
                            manager_memory_node='1', manager_policy='fixed', tracker_period='256')
            rows.append(item)
    return planned, table(rows)


def validate(sweep, exp, matrix):
    """Check the actual selections, completion and all expected summary keys."""
    with (sweep/'matrix.tsv').open() as f:
        require(list(csv.DictReader(f, delimiter='\t')) == matrix, f'{sweep} matrix changed')
    if exp == GUPS:
        # Native validation checks placement, reclaim, tracker, copy drain,
        # MGLRU restoration and all six traces against the source logs.
        subprocess.run([sys.executable, '-B', SCRIPTS/GUPS/'plot.py', sweep, '--verify-final'], check=True)
        data = {}
        for name in OUTPUTS[exp]:
            with (sweep/name).open() as f:
                data[name] = list(csv.DictReader(f))
        return data
    if exp != 'exp-10c':
        done = (sweep/'completed.tsv').read_text().splitlines()
        keys = {
            'exp-9': ('case','workload','iteration'),
            'exp-10a': ('case','policy','database','workload'),
            'exp-10b': ('case','policy','database','workload'),
            'exp-11': ('backend','outer_pages','database','workload'),
        }[exp]
        require(done == ['\t'.join(r[k] for k in keys) for r in matrix], f'{sweep} incomplete case log')
    out = {}
    for name in OUTPUTS[exp]:
        with (sweep/name).open() as f:
            actual = list(csv.DictReader(f))
        expected = []
        for row in matrix:
            if name in ('latency.csv', 'summary.csv'):
                ops = ['READ'] + (['UPDATE'] if row['workload']=='au' else [])
                if exp == 'exp-9':
                    ops.append('ALL')
                expected.extend(dict(row, operation=op) for op in ops)
            else:
                expected.append(row)
        keys = {
            'faults.csv': ('case','mode','outer_pages','workload','iteration'),
            'latency.csv': ('case','mode','outer_pages','workload','iteration','operation'),
            'p99_99.csv': ('case','policy','database','workload','mode','outer_pages'),
            'summary.csv': ('backend','mode','outer_pages','database','workload','operation'),
            'migration_per_page.csv': ('case','benchmark'),
        }[name]
        def identities(data):
            return Counter(tuple(row[k] for k in keys) for row in data)
        require(keys and len(identities(expected)) == len(expected) and
                identities(actual) == identities(expected), f'{sweep/name} unexpected or missing cases')
        out[name] = actual
    return out


def locks(*names):
    stack = ExitStack()
    stack.fds = {}
    try:
        for name in names:
            fd = os.open('/run/lock/'+name+'.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            lock = stack.enter_context(os.fdopen(fd, 'a'))
            stack.fds[name] = fd
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(f'Another process holds /run/lock/{name}.lock') from exc
        return stack
    except BaseException:
        stack.close()
        raise


def mask_state(restore=None):
    sys.path.insert(0, str(SCRIPTS/'setup/cmdc'))
    from setup_m5_dsa import check_idle
    with locks('hpca2027-cmd-ae', 'page_mig_testing', 'm5_manager'):
        check_idle()
        value = SELECTOR.read_text().strip() if SELECTOR.exists() else '0'
        require(value in ('0','1','2','3'), 'unknown Type2 mask')
        if restore is not None and value != restore:
            SELECTOR.write_text(restore+'\n')
            require(SELECTOR.read_text().strip() == restore, 'could not restore initial mask')
        return value


def execute(opts, jobs, plan, ping=None, publish=None, campaign_fd=None):
    require(os.geteuid() == 0, 'use sudo for --run')
    need_ab = any((opts.type2_mask == '3' and any(r['mode']=='82' for r in rows))
                  for exp, _, _, rows in jobs)
    require(not need_ab or (os.uname().release == RELEASE and SELECTOR.exists()),
            f'need {RELEASE} for A+B. For legacy figure runs use --figures-only --type2-mask 0')
    subprocess.run(['bash','-ec','source "$1"; check_fig11_platform','platform',
                    SCRIPTS/'setup/cmdc/fig11-platform.sh'],check=True)
    if opts.experiment is None and need_ab:
        nodes = Path('/sys/devices/system/node')
        require((nodes/'node0/cpulist').read_text().strip() == '0-15' and
                (nodes/'node1/cpulist').read_text().strip() == '16-31' and
                'memmap=241G!4G' in Path('/proc/cmdline').read_text().split(),
                'The full SPR4 A+B profile needs the Figure 10a CPU layout and memory reservation')
    if any(exp == GUPS for exp, *_ in jobs):
        require(campaign_fd is not None, 'missing CMD-C campaign lock')
        subprocess.run(['bash', SCRIPTS/GUPS/'run.sh', '--check-campaign'], check=True)
    initial = mask_state()
    config = dict(boot=BOOT.read_text().strip(), kernel=os.uname().release,
                  cmdline=Path('/proc/cmdline').read_text().strip(), mask=initial,
                  iterations=opts.iterations, figure_mode82_mask=opts.type2_mask, comparison=False,
                  manifests={tree:sha(AE/tree/'SHA256SUMS') for tree in ('scripts','software','assets','kernel')},
                  commands=[cmd for _, _, cmd, _ in jobs])
    results = results_dir(opts, RESULTS)
    if opts.resume_campaign:
        root = opts.resume_campaign.resolve()
        require(root.parent == results and root.name.startswith('rerun-'),
                'invalid campaign location, repeat the original --output-dir on resume')
        require((root/'plan.tsv').read_text() == plan and json.loads((root/'config.json').read_text()) == config,
                'plan, setup, boot, starting mask or scripts changed since this campaign')
    else:
        results.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix='rerun-'+stamp()+'-', dir=results))
        root.chmod(0o755)
        write(root/'config.json', json.dumps(config, indent=2)+'\n')
        write(root/'plan.tsv', plan)
    print(f'Campaign {root}', flush=True)
    def log(message):
        line = stamp()+' '+message
        print(line, flush=True)
        with (root/'progress.log').open('a') as f:
            print(line, file=f)
    def alert(event, text):
        if ping:
            receipt = ping(event, f'{root.name}\n{text}')
            log(f'Pushover {event}: {receipt}')
    status = 1
    total = sum(len(matrix) for _, _, _, matrix in jobs)
    completed = 0
    last = ''
    context = 'campaign initialization'
    combined = defaultdict(list)
    completed_sweeps = defaultdict(list)
    try:
        write(root/'exit_status','running\n')
        log(f"Starting {len(jobs)} sweeps, {shutil.disk_usage(root).free/2**30:.1f} GiB free")
        alert('Resuming' if opts.resume_campaign else 'Started',
              f'{total} measurements in {len(jobs)} sweeps. First in plan: {jobs[0][0]}.')
        for idx, (exp, iteration, cmd, matrix) in enumerate(jobs):
            label = f'iteration-{iteration}'
            context = f'{label}/{exp}'
            base = root/label
            group = base/exp
            group.mkdir(parents=True, exist_ok=True)
            checkpoint = group/'completed.json'
            resumed = checkpoint.exists()
            if resumed:
                entry = json.loads(checkpoint.read_text())
                sweep = group/entry['sweep']
                require(all(sha(sweep/k) == v for k,v in entry['sha256'].items()), f'{sweep} changed')
                data = validate(sweep, exp, matrix)
                log(f'Revalidated {sweep.relative_to(root)}')
            else:
                if (root/'STOP').exists():
                    status = 75
                    log('Stopped between sweeps by request')
                    alert('Paused', f'{completed}/{total} validated. Next: {context}.')
                    return status
                require(BOOT.read_text().strip() == config['boot'], 'boot changed')
                require(mask_state() == initial, 'initial Type2 mask changed')
                old = set(group.glob('sweep-*'))
                attempt = group / f'attempt-{len(list(group.glob("attempt-*.log")))+1:02d}-{stamp()}.log'
                context = f'{label}/{exp}, {attempt.name}'
                env = dict(os.environ, CMD_AE_RESULTS=str(base), CMD_AE_OUTPUT_DIR=str(results),
                           CMD_AE_TYPE2_MASK=opts.type2_mask,
                           PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1')
                request = [*cmd, '--run']
                inherited = ()
                if exp == GUPS:
                    request.extend(['--controller-fd', str(campaign_fd)])
                    inherited = (campaign_fd,)
                if idx == 0 and opts.shared_reset_confirmed:
                    request.append('--shared-reset-confirmed')
                log(f"Starting {label}/{exp} ({len(matrix)} cases), log {attempt.name}")
                try:
                    with attempt.open('x') as f:
                        subprocess.run(request, cwd=AE, env=env, stdin=subprocess.DEVNULL,
                                       stdout=f, stderr=subprocess.STDOUT, check=True, pass_fds=inherited)
                finally:
                    mask_state(initial)
                sweep, = set(group.glob('sweep-*')) - old
                data = validate(sweep, exp, matrix)
                files = ['matrix.tsv', *data.keys()]
                if exp == GUPS:
                    files.extend(('config.json','cleanup.json','mglru.json','final-idle.json','exit_status',
                                  'restored-idle.json','helper.json'))
                entry = dict(sweep=sweep.name, cases=len(matrix), finished=stamp(),
                             sha256={k:sha(sweep/k) for k in files})
                write(checkpoint, json.dumps(entry, indent=2)+'\n')
                log(f'Validated {sweep.relative_to(root)} ({len(matrix)} cases)')
            for name, records in data.items():
                for row in records:
                    combined[exp,name].append(dict(row, iteration=str(iteration),
                                                   sweep=str(sweep.relative_to(root))))
                dest = root/'combined'/exp
                dest.mkdir(parents=True, exist_ok=True)
                write(dest/name, table(combined[exp,name], ','))
            completed_sweeps[exp].append(sweep)
            if publish and iteration == opts.iterations:
                context = f'publishing {exp}'
                publish(exp, completed_sweeps[exp], results, 'measured')
                log(f'Published {exp} data and PNG under {results}')
            completed += len(matrix)
            last = f'{label}/{exp}'
            if len(jobs) > idx+1 and not resumed:
                alert('Figure complete', f'{last} passed. {completed}/{total} validated. Next: {jobs[idx+1][0]}.')
        log(f'Complete. Validated {completed} runs.')
        alert('Complete', f'{last} passed. All {completed}/{total} measurements validated.')
        status = 0
        return status
    except BaseException as error:
        log('Stopped. '+str(error))
        alert('Stopped', f'{completed}/{total} validated. Inspect {context} and progress.log ({type(error).__name__}).')
        raise
    finally:
        write(root/'exit_status', str(status)+'\n')


def publish(exp, sweeps, dest, origin, snc2=None):
    from cmdc_results import export
    require(not any(dest == sweep or sweep in dest.parents for sweep in sweeps),
            'Choose an output directory outside the source sweeps')
    # Compare against the runners' complete matrices so that a subset cannot
    # replace a published full figure. The 10d plotter checks its six cases.
    if exp != GUPS:
        plan = subprocess.check_output(['bash', SCRIPTS/exp/'run.sh', '--single-sweep', '--plan'], text=True)
        matrix = list(csv.DictReader(io.StringIO(plan), delimiter='\t'))
        for path in sweeps:
            validate(path, exp, matrix)
            marker = path.parent/'completed.json'
            if marker.exists():
                record = json.loads(marker.read_text())
                require(record['sweep']==path.name and record['cases']==len(matrix)
                        and all(sha(path/k)==v for k,v in record['sha256'].items()),
                        f'checkpoint mismatch at {marker}')
    export(exp, sweeps, dest, origin, snc2 if exp == GUPS else False)


def gups(opts):
    # The native GUPS runner owns both hardware locks and the two internal
    # passes. A unique receipt identifies this run even if latest.txt changes.
    cmd = ['bash', SCRIPTS/GUPS/'run.sh']
    cmd.append('--snc2' if opts.snc2 else '--snc-off')
    if opts.period_s is not None:
        cmd.extend(['--period-s',str(opts.period_s)])
    if not opts.run:
        plan = subprocess.check_output([*cmd, '--plan'], text=True)
        matrix = list(csv.DictReader(io.StringIO(plan), delimiter='\t'))
        sys.stdout.write(table([dict(experiment=GUPS, iteration=i, topology='snc2' if opts.snc2 else 'snc-off',
                                     type2_mask=3 if r['mode']=='82' else 0, **r)
                                for i in range(1,opts.iterations+1) for r in matrix]))
        return 0
    require(os.geteuid() == 0, 'use sudo for --run')
    tag = GUPS + ('-snc2' if opts.snc2 else '')
    if opts.period_s not in (None, 11):
        tag += f'-{opts.period_s}s'
    results = results_dir(opts, RESULTS)
    storage = results/tag
    require(not storage.is_symlink(), f'Unexpected link at {storage}')
    storage.mkdir(parents=True, exist_ok=True)
    records = Path(tempfile.mkdtemp(prefix='launcher-'+stamp()+'-', dir=storage))
    records.chmod(0o755)
    print(f'Launcher {records}', flush=True)
    runs = []
    def alert(event, text):
        if not opts.no_pushover:
            receipt = notify(event, f'{tag} {text}')
            print(f'Pushover {event} {receipt}', flush=True)
    try:
        alert('Started', f'{opts.iterations} iteration(s), six runs each.')
        for i in range(1, opts.iterations+1):
            receipt = records/f'iteration-{i}.txt'
            request = [*cmd, '--run', '--campaign-record', receipt]
            if i==1 and opts.shared_reset_confirmed:
                request.append('--shared-reset-confirmed')
            if opts.resume_campaign:
                request.extend(['--resume', opts.resume_campaign.resolve()])
            env = dict(os.environ, CMD_AE_OUTPUT_DIR=str(results), CMD_AE_RESULTS=str(results))
            subprocess.run(request, cwd=AE, check=True, env=env)
            run = Path(receipt.read_text().strip()).resolve(strict=True)
            require(run.parent==storage.resolve() and run.name.startswith('cgroup-reset-') and run not in runs,
                    'invalid GUPS campaign receipt')
            runs.append(run)
        publish(GUPS, runs, results, 'measured', opts.snc2)
        write(records/'exit_status','0\n')
        alert('Complete', f'{len(runs)*6} measurements validated and plotted.')
        return 0
    except BaseException:
        write(records/'exit_status','1\n')
        alert('Stopped', f'Check {records} and the raw sweep.')
        raise


def main():
    opts, extra = options()
    if opts.replay:
        sweeps = [p.resolve(strict=True) for p in opts.replay]
        require(len(set(sweeps))==len(sweeps), 'duplicate replay path')
        publish(opts.experiment, sweeps, results_dir(opts, RESULTS), 'replay', opts.snc2)
        return 0
    if opts.shortcut and os.geteuid()!=0:
        # The iteration shorthand is an explicit live request. Let sudo prompt
        # on the terminal, before opening locks or creating any output.
        os.execvp('sudo', ['sudo','--','python3','-u','-B',str(SCRIPTS/'run_cmdc.py'),*sys.argv[1:]])
    if opts.experiment == GUPS:
        return gups(opts)
    if not opts.run:
        _, plan = build(opts, extra)
        sys.stdout.write(plan)
        return 0
    # Avoid creating a user-owned file in the sticky /run/lock directory.
    require(os.geteuid() == 0, 'use sudo for --run')
    ping = None if opts.no_pushover else notify
    started = False
    def report(event, message):
        nonlocal started
        started = True
        return ping(event, message)
    try:
        jobs, plan = build(opts, extra)
        with locks(CAMPAIGN_LOCK) as held:
            return execute(opts, jobs, plan, report if ping else None,
                           publish=None if extra or opts.type2_mask!='3' else publish,
                           campaign_fd=held.fds[CAMPAIGN_LOCK])
    except BaseException as error:
        if ping and not started:
            receipt = ping('Launch failed', f'Check the CMD-C terminal before retrying ({type(error).__name__}).')
            print('Pushover launch failure:', receipt, file=sys.stderr)
        raise


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
