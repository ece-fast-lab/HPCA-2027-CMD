#!/usr/bin/env python3
"""Record one benchmark Redis daemon and stop it only after policy shutdown."""
import argparse
import json
from pathlib import Path
import select
import signal
import subprocess
import os


def identity(pid):
    proc = Path('/proc') / str(pid)
    if (proc / 'comm').read_text().strip() != 'redis-server':
        raise RuntimeError('Recorded PID is not Redis')
    cgroup = (proc / 'cgroup').read_text()
    if not any(line.split(':', 2)[-1] == '/app' for line in cgroup.splitlines()):
        raise RuntimeError('Redis is outside the benchmark app cgroup')
    ticks = (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]
    return {'pid': pid, 'start_ticks': ticks, 'cgroup': cgroup,
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def require_policy_stopped(root, policy, mode=84, batch_size=512, device='dsa0'):
    for name in ('m5_manager', 'kdamond.*'):
        result = subprocess.run(['pgrep', '-x', name], capture_output=True)
        if result.returncode != 1:
            raise RuntimeError(f'Cannot confirm {name} is absent')
    if policy == 'static_m5':
        if (root / 'manager_exit_status').read_text().strip() != '0':
            raise RuntimeError('Manager did not exit successfully; retaining Redis')
        log = (root / 'manager.log').read_text()
        if not all(token in log for token in
                   ('migration_inflight=0', 'PCM child reaped',
                    'workers joined, request mapping released')):
            raise RuntimeError('Manager drain unconfirmed; retaining Redis')
        result = subprocess.run(
            ['python3', str(Path(__file__).with_name('check_static_m5.py')), '--require-idle',
             '--mode', str(mode), '--batch-size', str(batch_size), '--device', device],
            check=True, capture_output=True, text=True)
        state = json.loads(result.stdout)
        if not state['valid']:
            raise RuntimeError('Tracker/module idle unconfirmed; retaining Redis')
        (root / 'static_m5_before_redis_shutdown.json').write_text(result.stdout)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('record', 'stop'))
    cli.add_argument('result_dir', type=Path)
    cli.add_argument('--policy', choices=('static_m5', 'damo'), required=True)
    cli.add_argument('--mode', type=int, choices=(0, 4, 16, 66, 82, 84), default=84)
    cli.add_argument('--batch-size', type=int, choices=(1, *range(32, 513, 32)), default=512)
    cli.add_argument('--device', default='dsa0')
    args = cli.parse_args()
    if args.mode == 16 and args.batch_size != 512:
        cli.error('CPU split-unmap experiment requires outer batch 512')
    if args.mode != 0 and args.batch_size == 1:
        cli.error('accelerator modes require batches 32..512')
    metadata = args.result_dir / 'redis_server_identity.json'
    if args.action == 'record':
        info = subprocess.check_output(
            ['redis-cli', '-h', '127.0.0.1', '-p', '15000', 'INFO', 'server'], text=True)
        fields = dict(line.split(':', 1) for line in info.splitlines()
                      if ':' in line and not line.startswith('#'))
        owner = identity(int(fields['process_id']))
        owner['redis_run_id'] = fields['run_id']
        with metadata.open('x') as stream:
            json.dump(owner, stream, indent=2)
            stream.write('\n')
        return
    owner = json.loads(metadata.read_text())
    require_policy_stopped(args.result_dir, args.policy, args.mode, args.batch_size, args.device)
    # A pidfd keeps the signal tied to this process, even if its PID is reused.
    fd = os.pidfd_open(owner['pid'])
    try:
        current = identity(owner['pid'])
        if any(current[key] != owner[key] for key in current):
            raise RuntimeError('Redis process identity changed; refusing to signal')
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        if not poll.poll(30000):
            raise RuntimeError('Owned Redis did not stop within 30s; no forced kill')
    finally:
        os.close(fd)
    (args.result_dir / 'redis_shutdown.json').write_text(json.dumps({
        'pid': owner['pid'], 'policy': args.policy,
        'policy_stopped': True, 'process_exit_confirmed': True,
        'signal': 'SIGTERM'}, indent=2) + '\n')


if __name__ == '__main__':
    main()
