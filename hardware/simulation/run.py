#!/usr/bin/env python3
"""Run CMD-P RTL tests with Questa. The default runs two unit tests."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
SMOKE = ('RUN_SINGLE_HINT', 'RUN_OUT_OF_ORDER')
ERROR = re.compile(r'WPPP_(?:INT_)?(?:CHECK_ERROR|TEST_FAIL):|\*\* (?:Fatal|Error):|Errors:\s*[1-9]', re.I)


def select():
    parser = argparse.ArgumentParser(description=__doc__)
    choose = parser.add_mutually_exclusive_group()
    choose.add_argument('--suite', choices=('smoke', 'unit', 'integration', 'atc', 'axi', 'all'),
                        default='smoke')
    choose.add_argument('--case', help='one test name from cases.txt')
    parser.add_argument('--list', action='store_true', help='show matching tests without running Questa')
    parser.add_argument('-j', '--jobs', type=int, default=1, help='parallel simulations per library')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('jobs must be positive')
    selected = {}
    for line in (HERE / 'cases.txt').read_text().splitlines():
        suite, top, name = line.split()
        if args.case:
            match = name == args.case
        else:
            match = args.suite in ('all', suite) or (args.suite == 'smoke' and name in SMOKE)
        if match:
            if name in selected:
                parser.error(f'Duplicate test {name}')
            selected[name] = (suite, top)
    if not selected:
        parser.error('No matching tests')
    return args, selected


def invoke(vsim, folder, tops, name=''):
    log = folder / ((name or 'compile') + '.log')
    env = dict(os.environ, CMDP_SIM=str(HERE), CMDP_GROUP=folder.name,
               CMDP_TOPS=' '.join(tops), CMDP_TEST=name)
    cmd = [vsim, '-c', '-l', os.devnull, '-do',
           'onerror {quit -code 2 -f}; do $env(CMDP_SIM)/questa.tcl; quit -f']
    with log.open('w') as output:
        proc = subprocess.run(cmd, cwd=folder, env=env, stdout=output, stderr=subprocess.STDOUT)
    passed = not name
    with log.open(errors='replace') as stream:
        for line in stream:
            if ERROR.search(line):
                return False
            if name and re.search(r'WPPP_TEST_PASS:\s+' + re.escape(name) + r'\b', line):
                passed = True
    return proc.returncode == 0 and passed


def main():
    args, selected = select()
    groups = {}
    for name, (suite, top) in selected.items():
        group = 'integration' if suite == 'atc' else suite
        groups.setdefault(group, {})[name] = top
    for group in groups:
        for path in (HERE / group / 'sources.f').read_text().splitlines():
            if not (HERE / path).is_file():
                sys.exit(f'Missing source {path}')
    if args.list:
        for name, (suite, top) in selected.items():
            print(suite, top, name)
        return 0
    vsim = shutil.which(os.environ.get('VSIM', 'vsim'))
    if not vsim:
        sys.exit('Set VSIM to the Questa vsim executable or add it to PATH')
    build = HERE / 'build'
    build.mkdir(exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix='run-', dir=build))
    print(f'Logs and libraries in {run}', flush=True)
    failures = []
    for group, cases in groups.items():
        directory = run / group
        directory.mkdir()
        print(f'Compiling {group}', flush=True)
        if not invoke(vsim, directory, sorted(set(cases.values()))):
            sys.exit(f"Compilation failed. See {directory / 'compile.log'}")
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            tasks = {name: pool.submit(invoke, vsim, directory, [top], name)
                     for name, top in cases.items()}
            for name, task in tasks.items():
                ok = task.result()
                print('PASS' if ok else 'FAIL', name, flush=True)
                if not ok:
                    failures.append(name)
    print(f'{len(selected)-len(failures)}/{len(selected)} tests passed')
    return int(bool(failures))


if __name__ == '__main__':
    sys.exit(main())
