"""Shared SPR4 sweep process, kernel snapshot and manager lifecycle helpers."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

from type2_options import record_options

TOOLS = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def manager_drained(log):
    return all(token in log for token in ('migration_inflight=0', 'PCM child reaped',
                                          'workers joined, request mapping released'))


def save(path, obj):
    path.write_text(json.dumps(obj, indent=2) + '\n')


def command(args, log, **kwargs):
    with log.open('w') as stream:
        subprocess.run(args, stdout=stream, stderr=subprocess.STDOUT, check=True, **kwargs)


def lock(name):
    file = (Path('/run/lock') / name).open('a')
    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return file


def snapshot(folder, phase, mode, batch):
    command([sys.executable, TOOLS/'check_static_m5.py', '--require-idle', '--mode', str(mode),
             '--batch-size', str(batch)], folder/f'static_m5_{phase}.json')
    record_options(folder, phase, mode)
    for name, source in [('vmstat','vmstat'), ('migrate_copy','migrate_copy_stats')]:
        (folder/f'{name}_{phase}.txt').write_bytes((Path('/proc')/source).read_bytes())


def dump(folder):
    # Only read records emitted by these two controls. Leave the system ring intact.
    fd = os.open('/dev/kmsg', os.O_RDONLY | os.O_NONBLOCK)
    try:
        os.lseek(fd, 0, os.SEEK_END)
        Path('/proc/cxl_migrate_batch').write_text('2048\n')
        Path('/proc/hppb_ctrl').read_text()
        with (folder/'log_time.txt').open('w') as stream:
            while True:
                try:
                    record = os.read(fd, 128 * 1024)
                except BlockingIOError:
                    break
                if not record:
                    break
                stream.write(record.decode(errors='replace').partition(';')[2])
    finally:
        os.close(fd)


def process_is_held(process):
    status = Path(f'/proc/{process.pid}/status').read_text()
    return '\nState:\tT' in status


def stop_manager(manager, folder, mode, batch):
    if manager.poll() is None:
        manager.terminate()
    status = manager.wait(timeout=20)
    require(status == 0 and manager_drained((folder/'manager.log').read_text()),
            f'm5_manager drain unconfirmed, inspect {folder}')
    snapshot(folder, 'after', mode, batch)
    return status


