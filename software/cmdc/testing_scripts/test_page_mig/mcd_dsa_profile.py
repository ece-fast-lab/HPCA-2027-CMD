#!/usr/bin/env python3
"""Owned-process memcached/static_m5 profile. Invoked by profile.sh as root.

The server stays alive until manager exit, final drain evidence and idle CSR
checks succeed. No SIGKILL is sent to a manager; failed shutdown retains the
server allocation and stops the outer runner.
"""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import time

import manager_profile

SCRIPT = Path(__file__).resolve().parent
REPO = SCRIPT.parents[1]
AE = REPO.parents[1]
YCSB = AE / 'software/ycsb'
WORKLOADS = AE / 'assets/ycsb/workloads'
APP = Path('/sys/fs/cgroup/app')
TOTAL = 6_000_000
ABORT = False


def interrupted(_signal, _frame):
    global ABORT
    ABORT = True


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def validate_ycsb(path, phase, workload, total=TOTAL):
    metrics = {}
    for line in path.read_text().splitlines():
        match = re.fullmatch(r'\[([^\]]+)\], ([^,]+), (.+)', line)
        if match:
            section, key, value = match.groups()
            metrics.setdefault((section, key), set()).add(value)
    def count(section, key):
        values = metrics.get((section, key), set())
        require(len(values) == 1, f'{path}: missing/inconsistent {section}/{key}')
        value = next(iter(values))
        require(value.isdigit(), f'{path}: invalid count {value}')
        return int(value)
    expected = ('INSERT',) if phase == 'load' else (('READ', 'UPDATE') if workload == 'au' else ('READ',))
    # Preload retains YCSB's default histogram measurement, whose count is
    # named Operations; raw query measurement calls it Total Operations.
    count_key = 'Operations' if phase == 'load' and ('INSERT', 'Total Operations') not in metrics else 'Total Operations'
    counts = {op: count(op, count_key) for op in expected}
    successes = {op: count(op, 'Return=OK') for op in expected}
    require(counts == successes and sum(counts.values()) == total and min(counts.values()) > 0,
            f'{path}: expected exactly {total} successful {expected} operations')
    for (section, key), values in metrics.items():
        if key.startswith('Return='):
            require(len(values) == 1, f'{path}: inconsistent return metric')
            value = next(iter(values))
            require(value.isdigit(), f'{path}: invalid return count')
            require(key == 'Return=OK' or int(value) == 0, f'{path}: {section}/{key}={value}')
            require(section in expected or section == 'CLEANUP' or int(value) == 0,
                    f'{path}: unexpected operation {section}')
    return {'valid': True, 'phase': phase, 'operations': counts, 'successful_operations': total}


def manager_drained(log):
    # A normal exit also reports joined workers and unmapped request storage.
    return all(token in log for token in ('migration_inflight=0', 'PCM child reaped'))


def server_stats():
    with socket.create_connection(('127.0.0.1', 15000), timeout=2) as connection:
        connection.sendall(b'stats\r\n')
        chunks = []
        while not b''.join(chunks).endswith(b'END\r\n'):
            block = connection.recv(16384)
            require(block, 'memcached closed its stats response')
            chunks.append(block)
            require(sum(map(len, chunks)) < 1_000_000, 'oversized stats response')
    text = b''.join(chunks).decode()
    return text, {key: value for key, value in re.findall(r'^STAT (\S+) (\S+)\r?$', text, re.M)}


class Profile:
    def __init__(self, iteration, workload):
        self.iteration, self.workload = iteration, workload
        self.output = Path(os.environ['PROFILE_RESULT_DIR']).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        for name in ('profile_metadata.txt', 'profile_exit_status', 'fault.log', 'migrate_copy_before.txt'):
            require(not (self.output / name).exists(), f'refusing to overwrite {name}')
        self.server = self.manager = self.client = self.tracer = None
        self.policy = os.environ.get('CMD_AE_POLICY', 'static_m5')
        require(self.policy in ('static_m5', 'damon'), 'unknown promotion policy')
        self.damon = None
        self.handles = []
        self.server_safe = True
        self.cgroup_before = {}
        self.errors = []
        self.events = {}

    def event(self, name):
        now = time.time()
        self.events[name] = now
        message = f'{time.strftime("%Y-%m-%dT%H:%M:%S%z")} {name}'
        print(message, flush=True)
        with (self.output / 'progress.log').open('a') as log:
            log.write(message + '\n')
        (self.output / 'phase_timestamps.json').write_text(json.dumps(self.events, indent=2) + '\n')

    def command(self, args, filename, check=True, timeout=60):
        with (self.output / filename).open('w') as log:
            result = subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        if check:
            require(result.returncode == 0, f'{filename}: command exit {result.returncode}')
        return result.returncode

    def launch(self, args, filename):
        log = (self.output / filename).open('w')
        self.handles.append(log)
        (self.output / (filename + '.command')).write_text(shlex.join(map(str, args)) + '\n')
        return subprocess.Popen(list(map(str, args)), stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)

    def selectors(self):
        expected = {'cxl_migrate_mode': '1', 'cxl_offload_mode': os.environ.get('DSA_EXPECTED_MODE', '84'),
                    'offload_migrate_batch_size': os.environ['DSA_EXPECTED_BATCH']}
        actual = {name: (Path('/proc') / name).read_text().strip() for name in expected}
        require(all(actual[name] == value for name, value in expected.items()),
                f'Migration selectors changed: {actual}')
        if expected['cxl_offload_mode'] == '0':
            require(expected['offload_migrate_batch_size'] in ('1', '512'), 'unsupported CPU batch')
            actual.update(copy_backend='cpu', copy_schedule='ordinary_cpu', backend_label='UCR-' + os.environ['DSA_EXPECTED_BATCH'])
        elif expected['cxl_offload_mode'] == '82':
            actual.update(copy_backend='cxl', completion_group_pages='32')
        else:
            actual['dsa_chunk_pages'] = Path('/sys/module/idxd_migrate/parameters/chunk_pages').read_text().strip()
            require(actual['dsa_chunk_pages'] == '32', f'DSA chunk selector changed: {actual}')
        return actual

    def idle(self, filename):
        self.command([sys.executable, SCRIPT / 'check_static_m5.py', '--require-idle',
                      '--mode', os.environ.get('DSA_EXPECTED_MODE', '84'),
                      '--batch-size', os.environ['DSA_EXPECTED_BATCH'],
                      '--device', os.environ.get('DSA_DEVICE', 'dsa0')], filename)

    def snapshot(self, suffix):
        for proc, label in (('interrupts', 'interrupt'), ('vmstat', 'vmstat'),
                            ('migrate_copy_stats', 'migrate_copy')):
            (self.output / f'{label}_{suffix}.txt').write_text((Path('/proc') / proc).read_text())
        settings = self.selectors()
        (self.output / f'migration_settings_{suffix}.txt').write_text(
            ''.join(f'{key}={value}\n' for key, value in settings.items()))
        self.idle(f'static_m5_{suffix}.json')
        if self.server and self.server.poll() is None:
            pid = self.server.pid
            for name in ('smaps_rollup', 'numa_maps', 'status', 'cgroup'):
                (self.output / f'mcd_{pid}_{name}_{suffix}.txt').write_text((Path('/proc') / str(pid) / name).read_text())
            self.command(['numastat', '-p', str(pid)], f'mcd_{pid}_numastat_{suffix}.txt')
            text, stats = server_stats()
            (self.output / f'memcached_stats_{suffix}.txt').write_text(text)
            (self.output / f'memcached_stats_{suffix}.json').write_text(json.dumps(stats, indent=2) + '\n')

    def configure_cgroup(self):
        if not APP.exists():
            self.command(['cgconfigparser', '-l', AE/'software/cmdc/config/cgconfig.conf'], 'cgconfig.log')
        require(not (APP / 'cgroup.procs').read_text().strip(), 'app cgroup has unowned processes')
        for name in ('cpuset.cpus', 'cpuset.mems', 'memory.high', 'memory.max'):
            self.cgroup_before[name] = (APP / name).read_text().strip()
        (self.output / 'cgroup_before.json').write_text(json.dumps(self.cgroup_before, indent=2) + '\n')
        for name, value in (('cpuset.cpus', '0-3'), ('cpuset.mems', '2'),
                            ('memory.high', 'max'), ('memory.max', str(100 * 1024**3))):
            (APP / name).write_text(value + '\n')

    def wait_client(self, timeout):
        deadline = time.monotonic() + timeout
        while self.client.poll() is None:
            require(not ABORT, 'profile interrupted')
            require(self.server.poll() is None, 'server exited during client operation')
            if self.damon:
                self.damon.check()
            if self.manager:
                require(self.manager.poll() is None, 'manager exited during the query')
            if self.tracer:
                require(self.tracer.poll() is None, 'BPF tracer exited during the query')
            require(time.monotonic() < deadline, 'YCSB deadline exceeded')
            time.sleep(0.2)
        require(self.client.returncode == 0, f'YCSB exited {self.client.returncode}')
        self.client = None

    def wait_marker(self, process, filename, marker, timeout):
        deadline = time.monotonic() + timeout
        while marker not in (self.output / filename).read_text():
            require(not ABORT, 'profile interrupted during startup')
            require(process.poll() is None, f'{filename}: process exited during startup')
            require(time.monotonic() < deadline, f'{filename}: startup marker timeout')
            time.sleep(0.1)

    def start_measurement(self):
        if os.environ.get('CMD_AE_TRACE_FAULTS', '1') == '1':
            self.tracer = self.launch(['stdbuf', '-oL', '-eL', 'bpftrace', REPO / 'testing_scripts/bpftrace_script/fault-latency-kprobe.bt',
                                       str(self.server.pid)], 'fault.log')
            self.wait_marker(self.tracer, 'fault.log', 'Tracing page fault latency', 30)
        if self.policy == 'damon':
            from damon_policy import DamonPolicy
            self.damon = DamonPolicy(self.output)
            self.server_safe = False
            self.damon.start()
            self.event('damon_started')
            lead = time.monotonic() + 5
        else:
            self.manager = self.launch(manager_profile.db_command(), 'manager.log')
            self.server_safe = False
            (self.output / 'manager_pid').write_text(str(self.manager.pid) + '\n')
            (self.output / 'manager_command.txt').write_text((self.output / 'manager.log.command').read_text())
            self.event('manager_started')
            lead = time.monotonic() + 5
            self.wait_marker(self.manager, 'manager.log', 'Tracker enabled:', 15)
            manager_profile.check_live(self.manager.pid, self.output, manager_profile.policy())
        while time.monotonic() < lead:
            require(not ABORT, 'interrupted before query')
            if self.damon:
                self.damon.check()
            else:
                require(self.manager.poll() is None, 'manager stopped before query')
            time.sleep(0.1)

    def stop_measurement(self):
        if self.damon:
            self.damon.check()
        self.stop_policy()
        if self.tracer:
            self.stop_owned(self.tracer, signal.SIGINT)
            require(self.tracer.returncode == 0, f'BPF tracer exited {self.tracer.returncode}')
            self.tracer = None

    def stop_policy(self):
        if self.damon:
            self.damon.stop()
            self.idle('static_m5_shutdown.json')
            self.server_safe = True
            self.damon = None
            self.event('damon_stopped_and_idle')
            return

        if not self.manager:
            return
        if self.manager.poll() is None:
            self.manager.send_signal(signal.SIGTERM)
        try:
            status = self.manager.wait(timeout=15)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError('manager shutdown unconfirmed; server allocation retained; no SIGKILL sent') from error
        (self.output / 'manager_exit_status').write_text(str(status) + '\n')
        require(status == 0 and manager_drained((self.output / 'manager.log').read_text()),
                'manager did not report a successful worker/PCM drain; server retained')
        self.idle('static_m5_shutdown.json')
        self.server_safe = True
        self.event('manager_stopped_and_idle')
        self.manager = None

    @staticmethod
    def stop_owned(process, first=signal.SIGTERM):
        if not process or process.poll() is not None:
            return
        os.killpg(process.pid, first)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)

    def execute(self):
        require(os.geteuid() == 0, 'Migration memcached profile requires root')
        self.selectors()
        self.idle('static_m5_profile_preflight.json')
        self.command(['bash', '-c', 'source "$1"', 'mcd-platform', str(AE / 'software/cmdc/config/env.sh')], 'platform_setup.log')
        Path('/proc/sys/kernel/numa_balancing').write_text('0\n')
        Path('/proc/offload_print_level').write_text('0\n')
        self.snapshot('before')
        self.configure_cgroup()
        metadata = {'kernel': os.uname().release, 'policy': self.policy, 'benchmark': 'mcd',
                    'workload': self.workload, 'iteration': self.iteration, 'qps': 55000,
                    'copy_mode': os.environ.get('DSA_EXPECTED_MODE', '84'),
                    'client_threads': 6, 'client_cpus': '25-30',
                    'client_node': 1, 'server_threads': 4, 'server_cpus': '0-3',
                    'preload_node': 2, 'query_nodes': '0,2', 'policy_lead_seconds': 5,
                    'kernel_counter_window': 'policy startup through confirmed policy shutdown'}
        if self.policy == 'static_m5':
            metadata['manager_lead_seconds'] = 5
        if metadata['copy_mode'] == '0':
            metadata.update(copy_backend='cpu', copy_schedule='ordinary_cpu', backend_label='UCR-' + os.environ['DSA_EXPECTED_BATCH'])
        elif metadata['copy_mode'] == '82':
            metadata.update(copy_backend='cxl', completion_group_pages=32)
        else:
            metadata['dsa_chunk_pages'] = 32
        (self.output / 'profile_metadata.txt').write_text(''.join(f'{k}={v}\n' for k, v in metadata.items()))
        self.server = self.launch(['cgexec', '-g', 'cpuset,memory:app', 'memcached', '-u', os.environ.get('CMD_AE_SERVICE_USER', 'nobody'),
                                  '-m', '16000', '-t', '4', '-M', '-I', '4m', '-p', '15000',
                                  '-l', '127.0.0.1', '-U', '0'], 'memcached.log')
        (self.output / 'server_pid').write_text(str(self.server.pid) + '\n')
        self.event('server_started')
        deadline = time.monotonic() + int(os.environ.get('REDIS_READY_TIMEOUT', '180'))
        while True:
            require(self.server.poll() is None, 'memcached startup failed')
            try:
                server_stats()
                break
            except OSError:
                require(time.monotonic() < deadline, 'memcached readiness timeout')
                time.sleep(0.2)
        common = ['numactl', '--membind=1', '-C', '25-30', str(YCSB / 'bin/ycsb.sh')]
        workload = str(WORKLOADS / f'workload{self.workload}')
        load_log = f'workload{self.workload}_Load_0.log'
        self.client = self.launch(common + ['load', 'memcached', '-s', '-P', workload,
                                 '-p', 'memcached.hosts=127.0.0.1:15000', '-threads', '6'], load_log)
        self.event('preload_started')
        self.wait_client(900)
        report = validate_ycsb(self.output / load_log, 'load', self.workload)
        (self.output / 'load_validation.json').write_text(json.dumps(report, indent=2) + '\n')
        _, stats = server_stats()
        require(int(stats['curr_items']) == TOTAL and int(stats['evictions']) == 0,
                'preload missing items or evicted data')
        self.event('preload_passed')
        self.snapshot('loaded')
        smaps = (Path('/proc') / str(self.server.pid) / 'smaps_rollup').read_text()
        require(re.search(r'^AnonHugePages:\s+0 kB$', smaps, re.M), 'server uses THP; expected 4KiB migration baseline')
        numa = (Path('/proc') / str(self.server.pid) / 'numa_maps').read_text()
        node2 = sum(int(n) for n in re.findall(r'\bN2=(\d+)', numa))
        require(node2 > 1_000_000, 'preload placement has less than 4GiB on CXL node2')
        self.command(['bash', AE / 'software/cmdc/config/core_pqos/set_mcd_llc.sh'], 'llc_setup.log')
        self.command(['pqos', '-s'], 'llc_configuration.txt')
        (APP / 'cpuset.mems').write_text('0,2\n')
        Path('/proc/tpm_stat').write_text('0\n')
        Path('/proc/hppb_ctrl').write_text('0\n')
        self.command(['dmesg', '-c', '--color=never'], 'kernel_preload.log')
        self.start_measurement()
        self.selectors()
        base = f'workload{self.workload}_qps55000_Run_0'
        self.client = self.launch(common + ['run', 'memcached', '-s', '-P', workload,
                                 '-p', 'memcached.hosts=127.0.0.1:15000', '-threads', '6', '-target', '55000',
                                 '-p', 'dataintegrity=false', '-p', 'measurementtype=raw',
                                 '-p', f'measurement.raw.output_file={self.output / (base + ".raw.log")}',
                                 '-p', 'memcached.protocol=binary'], base + '.log')
        self.event('query_started')
        self.wait_client(600)
        report = validate_ycsb(self.output / (base + '.log'), 'query', self.workload)
        (self.output / 'query_validation.json').write_text(json.dumps(report, indent=2) + '\n')
        self.event('query_passed')
        self.stop_measurement()
        self.snapshot('after')
        _, stats = server_stats()
        require(int(stats['evictions']) == 0 and int(stats['curr_items']) == TOTAL,
                'query changed expected item count or evicted data')
        Path('/proc/tpm_stat').read_text()
        Path('/proc/hppb_ctrl').read_text()
        self.command(['dmesg', '-c', '--color=never'], 'log_time.txt')

    def cleanup(self):
        if self.client:
            self.stop_owned(self.client)
            self.client = None
        try:
            self.stop_policy()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            self.errors.append(str(error))
        if self.tracer:
            self.stop_owned(self.tracer, signal.SIGINT)
        if self.server_safe:
            self.stop_owned(self.server)
            if self.cgroup_before:
                require(not (APP / 'cgroup.procs').read_text().strip(), 'app cgroup not empty after cleanup')
                for name, value in self.cgroup_before.items():
                    (APP / name).write_text(value + '\n')
        else:
            retained = {'server_pid': self.server.pid if self.server else None,
                        'manager_pid': self.manager.pid if self.manager else None,
                        'policy': self.policy, 'reason': 'policy shutdown unconfirmed; retaining server allocation'}
            (self.output / 'retained_processes.json').write_text(json.dumps(retained, indent=2) + '\n')
        self.command(['dmesg', '--color=never'], 'kernel_exit.log', check=False)
        for handle in self.handles:
            handle.close()


def main():
    require(len(sys.argv) == 3 and sys.argv[2] in ('au', 'cu'), 'usage: mcd_dsa_profile.py ITERATION au|cu')
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, interrupted)
    profile = Profile(sys.argv[1], sys.argv[2])
    try:
        profile.execute()
    except (RuntimeError, OSError, subprocess.SubprocessError, KeyError) as error:
        profile.errors.append(str(error))
        print(f'mcd profile failed: {error}', flush=True)
    finally:
        try:
            profile.cleanup()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            profile.errors.append('cleanup: ' + str(error))
        status = 0 if not profile.errors else 1
        (profile.output / 'profile_exit_status').write_text(str(status) + '\n')
        (profile.output / 'lifecycle_status.json').write_text(json.dumps(
            {'valid': status == 0, 'errors': profile.errors, 'server_released': profile.server_safe,
             'phase_timestamps': profile.events}, indent=2) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
