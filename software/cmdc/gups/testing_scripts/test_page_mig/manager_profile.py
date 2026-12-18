"""Placement and startup checks for the SPR4 MMIO migration manager."""
import json
import os
from pathlib import Path
import sys
import time

LIB = Path(__file__).resolve().parents[2]
MANAGER = LIB.parents[2] / 'build/exp-10d/m5_manager'
CPU = 31


def memory_policy(cxl=2, prefer_dram=False):
    # On SNC-1 node 1 is CXL. Only the GUPS runner supports that layout.
    if cxl not in (1, 2) or (cxl == 2 and prefer_dram):
        raise ValueError('SNC-2 requires strict manager memory binding to node 1')
    return '--preferred=0' if prefer_dram else f'--membind={cxl - 1}'


def prefix(cxl=2, prefer_dram=False):
    memory = memory_policy(cxl, prefer_dram)
    if not Path(f'/sys/devices/system/cpu/cpu{CPU}/node{cxl - 1}').is_dir():
        raise RuntimeError(f'CPU {CPU} must belong to DRAM node {cxl - 1}')
    return ['numactl', '-C', str(CPU), memory]


def policy():
    return os.environ.get('CMD_AE_MANAGER_POLICY', 'adaptive')


def db_args(rate_policy, tracking_only=False):
    if rate_policy not in ('adaptive', 'fixed'):
        raise ValueError(f'Unknown manager policy {rate_policy}')
    args = ['-a', '1024', '-s', '10', '-l', '5', '-R', '32']
    if rate_policy == 'fixed':
        args.append('-A')
    if tracking_only:
        args.append('-m')
    return args


def db_command():
    return [*prefix(), str(MANAGER), *db_args(policy())]


def check_live(pid, folder, rate_policy, tracking_only=False):
    """Sample the running manager once. No device access or background sampler."""
    proc = Path('/proc') / str(pid)
    log = folder / 'manager.log'
    deadline = time.monotonic() + 15
    while True:
        text = log.read_text()
        if 'Tracker enabled:' in text:
            break
        if not proc.exists() or time.monotonic() >= deadline:
            raise RuntimeError(f'manager did not enable tracking in {folder}')
        time.sleep(0.05)
    actual = (proc / 'cmdline').read_bytes().decode().rstrip('\0').split('\0')
    migration = 'disabled' if tracking_only else 'enabled'
    expected = (f'M5 mode=MMIO migration={migration} policy={rate_policy} source_node=2 target_node=0 '
                'accumulate=1024 sleep_ms=10 history=5 traffic_rate=32')
    threads = {}
    for status in (proc / 'task').glob('*/status'):
        try:
            fields = status.read_text().splitlines()
        except FileNotFoundError:
            continue  # A short-lived thread finished during this snapshot.
        data = dict(line.split(':', 1) for line in fields if ':' in line)
        threads[status.parent.name] = data['Cpus_allowed_list'].strip()
    maps = [line.split() for line in (proc / 'numa_maps').read_text().splitlines()]
    private = {row[2]: row[1] for row in maps if len(row) > 2 and row[2] in ('heap', 'stack')}
    valid = (actual[1:] == db_args(rate_policy, tracking_only) and
             expected in text and 'Tracker enabled: CSR8=0x80000020' in text and
             Path(f'/sys/devices/system/cpu/cpu{CPU}/node1').is_dir() and
             str(pid) in threads and set(threads.values()) == {str(CPU)} and
             private == {'heap': 'bind:1', 'stack': 'bind:1'})
    report = dict(pid=pid, command=actual, cpu_node=1, thread_cpus=threads,
                  private_memory_policy=private, policy=rate_policy, valid=valid)
    (folder / 'manager_placement.json').write_text(json.dumps(report, indent=2) + '\n')
    if not valid:
        raise RuntimeError(f'check manager placement and startup policy in {folder}')


if __name__ == '__main__':
    action = sys.argv[1]
    if action == 'command':
        print(*db_command(), sep='\n')
    elif action == 'metadata':
        print('manager_args=' + ' '.join(db_args(policy())))
        print(f'manager_core={CPU}\nmanager_cpu_node=1\nmanager_memory_node=1')
        print(f'manager_policy={policy()}\nhelper_batch_size=2048')
    elif action == 'check':
        check_live(int(sys.argv[2]), Path(sys.argv[3]), policy())
    else:
        raise SystemExit('Expected command, metadata or check')
