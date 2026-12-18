#!/usr/bin/env python3
"""Supervised Tarantool/static_m5 profile with direct server-side checks."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import yaml
import mcd_dsa_profile as shared
from mcd_dsa_profile import APP, AE, REPO, SCRIPT, YCSB, WORKLOADS, require, validate_ycsb


def decode_console(data):
    text = data.decode().replace('\r\n', '\n')
    start = text.find('---\n')
    require(start >= 0, 'admin response lacks a YAML frame')
    values = yaml.safe_load(text[start:])
    require(isinstance(values, list) and len(values) == 1 and isinstance(values[0], str),
            f'admin console error or malformed response: {values}')
    value = json.loads(values[0])
    require(isinstance(value, dict), 'admin response must contain a JSON object')
    return value


def samples_digest(snapshot):
    samples = snapshot.get('samples')
    require(isinstance(samples, list) and len(samples) == 128, 'expected 128 sampled tuples')
    require(all(isinstance(row, list) and len(row) >= 3 and len(row) % 2 == 1 and
                all(isinstance(field, str) for field in row) for row in samples),
            'invalid sampled tuple shape or contents')
    require(len({row[0] for row in samples}) == 128, 'duplicate sampled tuple keys')
    return hashlib.sha256(json.dumps(samples, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


class Profile(shared.Profile):
    def __init__(self, iteration, workload):
        super().__init__(iteration, workload)
        self.smoke = os.environ.get('TARANTOOL_DSA_SMOKE', '0') == '1'
        require(not self.smoke or workload == 'cu', 'smoke check must be read-only CU')
        self.records = 131072 if self.smoke else 6_000_000
        self.operations = 1_100_000 if self.smoke else 6_000_000
        self.runtime = None
        self.loaded_digest = None

    def stats(self):
        require(self.runtime is not None, 'runtime directory is not initialized')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(str(self.runtime / 'admin.sock'))
            stream.sendall(b"require('json').encode(dsa_profile_snapshot())\n")
            data = b''
            while b'\n...\n' not in data:
                block = stream.recv(16384)
                require(block, 'admin console closed without a complete response')
                data += block
                require(len(data) <= 1_000_000, 'oversized admin response')
        value = decode_console(data)
        expected = {'status': 'running', 'space_id': 1024, 'engine': 'memtx',
                    'temporary': True, 'primary_type': 'HASH', 'wal_mode': 'none',
                    'memtx_memory': 17179869184}
        require(all(value.get(k) == v for k, v in expected.items()), f'Tarantool settings changed: {value}')
        return value

    def snapshot(self, suffix):
        for proc, label in (('interrupts', 'interrupt'), ('vmstat', 'vmstat'),
                            ('migrate_copy_stats', 'migrate_copy')):
            (self.output / f'{label}_{suffix}.txt').write_text((Path('/proc') / proc).read_text())
        (self.output / f'migration_settings_{suffix}.txt').write_text(
            ''.join(f'{k}={v}\n' for k, v in self.selectors().items()))
        self.idle(f'static_m5_{suffix}.json')
        if self.server and self.server.poll() is None:
            pid = self.server.pid
            for name in ('smaps_rollup', 'numa_maps', 'status', 'cgroup'):
                (self.output / f'tarantool_{pid}_{name}_{suffix}.txt').write_text(
                    (Path('/proc') / str(pid) / name).read_text())
            self.command(['numastat', '-p', str(pid)], f'tarantool_{pid}_numastat_{suffix}.txt')
            (self.output / f'tarantool_stats_{suffix}.json').write_text(json.dumps(self.stats(), indent=2) + '\n')

    def execute(self):
        require(os.geteuid() == 0, 'Migration Tarantool profile requires root')
        self.selectors()
        self.idle('static_m5_profile_preflight.json')
        self.command(['bash', '-c', 'source "$1"', 'tarantool-platform', str(AE / 'software/cmdc/config/env.sh')],
                     'platform_setup.log')
        Path('/proc/sys/kernel/numa_balancing').write_text('0\n')
        Path('/proc/offload_print_level').write_text('0\n')
        self.snapshot('before')
        self.configure_cgroup()
        self.runtime = Path(tempfile.mkdtemp(prefix='tt-dsa-', dir='/dev/shm'))
        (self.output / 'runtime_directory.txt').write_text(str(self.runtime) + '\n')
        metadata = {'kernel': os.uname().release, 'policy': self.policy, 'benchmark': 'tarantool',
                    'workload': self.workload, 'iteration': self.iteration, 'qps': 55000,
                    'copy_mode': os.environ.get('DSA_EXPECTED_MODE', '84'),
                    'client_threads': 8, 'client_cpus': '21-30', 'client_node': 1,
                    'server_cpus': '0-3', 'preload_node': 2, 'query_nodes': '0,2',
                    'policy_lead_seconds': 5, 'smoke': int(self.smoke),
                    'recordcount': self.records, 'operationcount': self.operations,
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
        self.server = self.launch(['cgexec', '-g', 'cpuset,memory:app', 'taskset', '-c', '0-3', 'env',
                                  f'TARANTOOL_WORK_DIR={self.runtime}', 'TARANTOOL_PORT=3303',
                                  'TARANTOOL_MEMTX_MEMORY=17179869184',
                                  f'TARANTOOL_ADMIN_SOCKET={self.runtime / "admin.sock"}',
                                  '/usr/bin/tarantool', REPO / 'testing_scripts/db_bench/tarantool-ycsb.lua'],
                                 'tarantool.log')
        (self.output / 'server_pid').write_text(str(self.server.pid) + '\n')
        self.event('server_started')
        deadline = time.monotonic() + int(os.environ.get('REDIS_READY_TIMEOUT', '180'))
        while True:
            require(self.server.poll() is None, 'Tarantool startup failed')
            try:
                require(self.stats()['tuple_count'] == 0, 'fresh server contains unexpected tuples')
                with socket.create_connection(('127.0.0.1', 3303), timeout=2):
                    break
            except OSError:
                require(not shared.ABORT and time.monotonic() < deadline, 'Tarantool readiness timeout')
                time.sleep(0.2)
        common = ['numactl', '--membind=1', '-C', '21-30', str(YCSB / 'bin/ycsb.sh')]
        props = ['-P', str(WORKLOADS / f'workload{self.workload}'),
                 '-p', 'tarantool.host=127.0.0.1', '-p', 'tarantool.port=3303', '-p', 'tarantool.space=1024',
                 '-threads', '8', '-p', f'recordcount={self.records}', '-p', f'operationcount={self.operations}']
        load_log = f'workload{self.workload}_Load_0.log'
        self.client = self.launch(common + ['load', 'tarantool', '-s'] + props, load_log)
        self.event('preload_started')
        self.wait_client(900)
        report = validate_ycsb(self.output / load_log, 'load', self.workload, self.records)
        (self.output / 'load_validation.json').write_text(json.dumps(report, indent=2) + '\n')
        stats = self.stats()
        require(stats['tuple_count'] == self.records, 'server tuple count differs from preload')
        self.loaded_digest = samples_digest(stats)
        self.event('preload_passed')
        self.snapshot('loaded')
        smaps = (Path('/proc') / str(self.server.pid) / 'smaps_rollup').read_text()
        require(re.search(r'^AnonHugePages:\s+0 kB$', smaps, re.M), 'server uses THP; expected 4KiB mappings')
        numa = (Path('/proc') / str(self.server.pid) / 'numa_maps').read_text()
        node2 = sum(int(n) for n in re.findall(r'\bN2=(\d+)', numa))
        require(node2 > (10000 if self.smoke else 1_000_000), 'insufficient CXL preload placement')
        self.command(['bash', '-e', AE / 'software/cmdc/config/core_pqos/set_mcd_llc.sh'], 'llc_setup.log')
        self.command(['pqos', '-s'], 'llc_configuration.txt')
        (APP / 'cpuset.mems').write_text('0,2\n')
        Path('/proc/tpm_stat').write_text('0\n')
        Path('/proc/hppb_ctrl').write_text('0\n')
        self.command(['dmesg', '-c', '--color=never'], 'kernel_preload.log')
        self.start_measurement()
        self.selectors()
        base = f'workload{self.workload}_qps55000_Run_0'
        self.client = self.launch(common + ['run', 'tarantool', '-s'] + props +
                                 ['-target', '55000', '-p', 'measurementtype=raw',
                                  '-p', f'measurement.raw.output_file={self.output / (base + ".raw.log")}'],
                                 base + '.log')
        self.event('query_started')
        self.wait_client(600)
        report = validate_ycsb(self.output / (base + '.log'), 'query', self.workload, self.operations)
        (self.output / 'query_validation.json').write_text(json.dumps(report, indent=2) + '\n')
        self.event('query_passed')
        self.stop_measurement()
        self.snapshot('after')
        stats = self.stats()
        require(stats['tuple_count'] == self.records, 'query changed server tuple count')
        final_digest = samples_digest(stats)
        if self.workload == 'cu':
            require(final_digest == self.loaded_digest, 'sampled CU tuple contents changed during migration')
        (self.output / 'sample_validation.json').write_text(json.dumps({
            'valid': True, 'sample_count': 128, 'tuple_count': stats['tuple_count'],
            'loaded_sha256': self.loaded_digest, 'after_sha256': final_digest,
            'unchanged_required': self.workload == 'cu',
            'limitations': 'Samples do not prove full data integrity or that every sampled page migrated.'}, indent=2) + '\n')
        Path('/proc/tpm_stat').read_text()
        Path('/proc/hppb_ctrl').read_text()
        self.command(['dmesg', '-c', '--color=never'], 'log_time.txt')

    def cleanup(self):
        try:
            super().cleanup()
        finally:
            if self.runtime and self.runtime.exists():
                logs = self.output / 'runtime_logs'
                logs.mkdir(exist_ok=True)
                for path in self.runtime.iterdir():
                    if path.is_file() and not path.is_symlink():
                        target = logs / path.name
                        shutil.copy2(path, target)
                        target.chmod(0o644)
                if self.server_safe and (not self.server or self.server.poll() is not None):
                    shutil.rmtree(self.runtime)
                else:
                    (self.output / 'retained_runtime.txt').write_text(str(self.runtime) + '\n')


def main():
    require(len(sys.argv) == 3 and sys.argv[2] in ('au', 'cu'), 'usage: tarantool_dsa_profile.py ITERATION au|cu')
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, shared.interrupted)
    profile = Profile(sys.argv[1], sys.argv[2])
    try:
        profile.execute()
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, yaml.YAMLError) as error:
        profile.errors.append(str(error))
        print(f'Tarantool profile failed: {error}', flush=True)
    finally:
        try:
            profile.cleanup()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            profile.errors.append('cleanup: ' + str(error))
        status = 0 if not profile.errors else 1
        (profile.output / 'profile_exit_status').write_text(str(status) + '\n')
        (profile.output / 'lifecycle_status.json').write_text(json.dumps({
            'valid': status == 0, 'errors': profile.errors, 'server_released': profile.server_safe,
            'phase_timestamps': profile.events}, indent=2) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
