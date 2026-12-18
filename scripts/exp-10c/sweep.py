#!/usr/bin/env python3
"""Plan or run the static_m5 graph migration experiment on SPR4."""
import argparse
import csv
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from collect import CASES, GRAPHS, collect, measure, require, validate_graph

HERE = Path(__file__).resolve().parent
AE = HERE.parents[1]
LIB = AE / 'software/cmdc'
TOOLS = LIB / 'testing_scripts/test_page_mig'
sys.path.insert(0, str(TOOLS))
import manager_profile
from sweep_runtime import command, dump, lock, process_is_held, save, snapshot, stop_manager

ASSETS = AE / 'assets/gapbs'
MANAGER = manager_profile.MANAGER
CGROOT = Path('/sys/fs/cgroup')
ABORT = False


def interrupted(_sig, _frame):
    global ABORT
    ABORT = True


def matrix(stream, cases, benchmarks):
    writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
    writer.writerow(('case','benchmark','mode','outer_pages','graph','trials','policy'))
    for case in cases:
        for bench in benchmarks:
            graph, trials, _ = GRAPHS[bench]
            writer.writerow((case, bench, *CASES[case], graph, trials, 'static_m5'))


def placement(cgroup, folder, phase, pid=None):
    data = {'effective_mems': (cgroup/'cpuset.mems.effective').read_text().strip(),
            'effective_cpus': (cgroup/'cpuset.cpus.effective').read_text().strip(),
            'demotion_enabled': Path('/sys/kernel/mm/numa/demotion_enabled').read_text().strip(),
            'numa_balancing': Path('/proc/sys/kernel/numa_balancing').read_text().strip()}
    save(folder/f'placement_{phase}.json', data)
    require(data['effective_mems'] == '0,2' and
            data['effective_cpus'] == '0-19' and data['demotion_enabled'] in ('true', '1') and
            data['numa_balancing'] == '0', f'incorrect {phase} settings: {data}')
    if pid:
        for entry in ('status', 'numa_maps'):
            (folder/f'graph_{entry}_{phase}.txt').write_bytes((Path('/proc')/str(pid)/entry).read_bytes())


def run_graph(folder, case, bench, build):
    mode, batch = CASES[case]
    graph_name, trials, _ = GRAPHS[bench]
    folder.mkdir(parents=True)
    scope = CGROOT / ('cmd-ae-10c-' + str(os.getpid()))
    scope.mkdir()
    graph = manager = None
    drained = True
    completed = False
    try:
        (scope/'cpuset.cpus').write_text('0-19\n')
        # The 16 GiB BFS/CC graph exceeds SNC node 0, so CXL node 2 is allowed from
        # launch. Local allocation fills DRAM first; the overflow lands on CXL.
        (scope/'cpuset.mems').write_text('0,2\n')
        (scope/'memory.max').write_text(str(100 * 1024**3))
        placement(scope, folder, 'before')
        snapshot(folder, 'before', mode, batch)
        os.sync()
        Path('/proc/sys/vm/drop_caches').write_text('3\n')
        # Reset helper counts and the kernel timer for this case. The earlier
        # window's helper print is excluded by the end-of-run kmsg cursor.
        Path('/proc/cxl_migrate_batch').write_text('2048\n')
        Path('/proc/hppb_ctrl').write_text('0\n')
        cmd = ['bash', '-c', 'echo "$$" > "$1/cgroup.procs" && shift && exec "$@"',
               'gapbs', scope, build/bench, '-f', ASSETS/'graphs'/graph_name, '-n', str(trials)]
        env = dict(os.environ, OMP_NUM_THREADS='20', OMP_DYNAMIC='FALSE', OMP_THREAD_LIMIT='20',
                   OMP_PLACES=','.join('{%d}' % cpu for cpu in range(20)), OMP_PROC_BIND='close',
                   CMD_AE_GAPBS_HOLD='1')
        manager_cmd = [*manager_profile.prefix(), MANAGER,
                       '-a', '512', '-s', '10', '-l', '5', '-R', '32']
        save(folder/'command.json', {'graph': list(map(str,cmd)), 'manager': list(map(str,manager_cmd)),
                                     'OMP_NUM_THREADS': 20, 'OMP_PLACES': env['OMP_PLACES']})
        with (folder/'output.log').open('w') as stream:
            start = time.monotonic()
            graph = subprocess.Popen(cmd, env=env, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        (folder/'graph_pid').write_text(str(graph.pid)+'\n')
        while time.monotonic() - start < 24:
            require(not ABORT and graph.poll() is None, 'graph exited or was interrupted before release')
            time.sleep(0.05)
        release = time.monotonic() - start
        with (folder/'manager.log').open('w') as stream:
            manager = subprocess.Popen(manager_cmd, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        drained = False
        (folder/'manager_pid').write_text(str(manager.pid)+'\n')
        placement(scope, folder, 'released', graph.pid)
        while True:
            require(not ABORT, 'interrupted during measurement')
            require(graph.poll() is None and manager.poll() is None, 'graph or manager exited prematurely')
            if process_is_held(graph):
                validate_graph((folder/'output.log').read_text(), bench)
                break
            require(time.monotonic() - start < 3600, 'graph timed out')
            time.sleep(0.1)
        manager_exit = stop_manager(manager, folder, mode, batch)
        drained = True
        placement(scope, folder, 'after', graph.pid)
        dump(folder)
        graph.send_signal(signal.SIGCONT)
        graph_exit = graph.wait(timeout=30)
        require(graph_exit == 0, f'graph exited {graph_exit}')
        save(folder/'lifecycle.json', dict(case=case, benchmark=bench, release_seconds=release,
                                           graph_exit=graph_exit, manager_exit=manager_exit))
        measure(folder, case, bench)
        completed = True
    finally:
        # An interrupted graph stays allocated until all manager work is drained.
        if manager is not None and not drained:
            print(f'Draining manager {manager.pid} before releasing graph {graph.pid}; evidence in {folder}', file=sys.stderr)
            if graph is not None and graph.poll() is None:
                graph.send_signal(signal.SIGSTOP)
            stop_manager(manager, folder, mode, batch)
            drained = True
        if drained and graph is not None and graph.poll() is None:
            graph.terminate()
            graph.send_signal(signal.SIGCONT)
            graph.wait(timeout=15)
        if drained:
            scope.rmdir()
        if not completed:
            print(f'Incomplete case, inspect {folder}', file=sys.stderr)


def run(cases, benches, confirm):
    subprocess.run(['bash', '-ec', 'source "$1"; check_fig11_platform', 'platform',
                    AE/'scripts/setup/cmdc/fig11-platform.sh'], check=True)
    require(os.sysconf('SC_PAGE_SIZE') == 4096 and Path('/sys/devices/system/node/node2/meminfo').exists(),
            'requires 4 KiB pages and CXL node 2')
    require({'memory','cpuset'} <= set((CGROOT/'cgroup.subtree_control').read_text().split()),
            'root cgroup must delegate memory and cpuset')
    with lock('hpca2027-cmd-ae.lock'):
        for tree in ('scripts', 'software', 'assets', 'assets/gapbs', 'kernel'):
            subprocess.run(['sha256sum','--check','--quiet','SHA256SUMS'], cwd=AE/tree, check=True)
        base = Path(os.environ.get('CMD_AE_RESULTS', AE/'results'))/'exp-10c'
        base.mkdir(parents=True, exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix='sweep-', dir=base))
        out.chmod(0o755)
        print(f'Results under {out}', flush=True)
        (out/'boot_cmdline.txt').write_bytes(Path('/proc/cmdline').read_bytes())
        (out/'kernel.txt').write_text(os.uname().release+'\n')
        with (out/'matrix.tsv').open('w') as f:
            matrix(f, cases, benches)
        command(['numactl','--hardware'], out/'numa.txt')
        command(['bash', AE/'scripts/setup/build-helpers.sh'], out/'setup-build.log')
        build = AE/'build/exp-10c'
        build.mkdir(parents=True, exist_ok=True)
        for bench in benches:
            command(['g++','-O3','-std=c++11','-fopenmp', AE/'software/gapbs/src'/f'{bench}.cc', '-o', build/bench],
                    out/f'build-{bench}.log')
        for case in cases:
            require(not ABORT, 'interrupted')
            mode, batch = CASES[case]
            args = [sys.executable, AE/'scripts/setup/cmdc/setup_m5_dsa.py', '--mode', str(mode), '--batch-size', str(batch),
                    '--platform-tuning', '--kernel-tree', LIB, '--log-dir', out/'setup'/case,'--apply']
            if confirm:
                args.append('--shared-reset-confirmed')
            command(args, out/f'{case}-setup.log')
            confirm = False
            with lock('page_mig_testing.lock'):
                # Allocate nine cache ways to the application and keep CPU 31 online for the manager.
                for idx, cmd in enumerate((['pqos','-R'], ['pqos','-e','llc@0:1=0x7FC0'],
                                           ['pqos','-a','llc:1=0-19'], ['pqos','-e','llc@0:2=0x003F'],
                                           ['pqos','-a','llc:2=31'])):
                    command(cmd, out/f'{case}-llc-{idx}.log')
                for bench in benches:
                    require(not ABORT, 'interrupted')
                    print(f'{case} {bench}', flush=True)
                    run_graph(out/case/bench, case, bench, build)
        collect(out)
        print(out/'migration_per_page.csv', flush=True)
        # The figure is optional; a plotting failure leaves the measured CSV intact.
        if subprocess.run([sys.executable, HERE/'plot.py', out]).returncode:
            print(f'Plotting failed; redraw with: bash {HERE}/run.sh --plot {out}', file=sys.stderr)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    action = cli.add_mutually_exclusive_group()
    action.add_argument('--plan', action='store_true')
    action.add_argument('--run', action='store_true')
    cli.add_argument('--case', choices=CASES)
    cli.add_argument('--benchmark', choices=GRAPHS)
    cli.add_argument('--shared-reset-confirmed', action='store_true')
    args = cli.parse_args()
    cases, benches = ([args.case] if args.case else CASES), ([args.benchmark] if args.benchmark else GRAPHS)
    if args.run:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, interrupted)
        run(cases, benches, args.shared_reset_confirmed)
    else:
        matrix(sys.stdout, cases, benches)


if __name__ == '__main__':
    main()
