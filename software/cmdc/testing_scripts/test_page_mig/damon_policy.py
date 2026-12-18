"""Run the packaged SPR4 DAMON promotion preset under the experiment lock."""
import errno
import json
from pathlib import Path
import sys
import time

AE = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(AE / 'software/cmdc/tools/damo'))
import _damon
import _damon_sysfs as damon_fs

PRESET = AE / 'software/cmdc/config/test_p10.json'
ROOT = Path('/sys/kernel/mm/damon/admin/kdamonds')


def preset():
    daemon, = json.loads(PRESET.read_text())['kdamonds']
    return _damon.Kdamond.from_kvpairs(daemon)


def check_range(node=Path('/sys/devices/system/node/node2')):
    ctx, = preset().contexts
    target, = ctx.targets
    region, = target.regions
    block_bytes = int(Path('/sys/devices/system/memory/block_size_bytes').read_text(), 16)
    for i in range(region.start // block_bytes, (region.end - 1) // block_bytes + 1):
        path = node / f'memory{i}/state'
        if not path.is_file() or path.read_text().strip() != 'online':
            raise RuntimeError(f'DAMON test_p10 requires online CXL node 2 memory at {i * block_bytes:#x}')


def worker_pid(path):
    # pid_show() in this kernel uses mutex_trylock against DAMON sysfs commands.
    deadline = time.monotonic() + 1
    while True:
        try:
            return int(path.read_text())
        except OSError as error:
            if error.errno != errno.EBUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def checked(error):
    if error:
        raise RuntimeError(str(error))


class DamonPolicy:
    def __init__(self, output):
        self.output = output
        self.saved = None
        self.pid = None
        self.state = ROOT / '0/state'
        self.pid_file = ROOT / '0/pid'

    def start(self):
        check_range()
        for state in ROOT.glob('*/state'):
            if state.read_text().strip() != 'off':
                raise RuntimeError(f'DAMON is already active at {state}')
        for path in Path('/sys/module').glob('damon_*/parameters/enable*'):
            if path.name in ('enabled', 'enable') and path.read_text().strip().lower() in ('1', 'on', 'y'):
                raise RuntimeError(f'DAMON module active at {path}')
        self.saved = damon_fs.current_kdamonds()
        checked(damon_fs.stage_kdamonds([preset()]))
        (self.output / 'damon-preset.json').write_bytes(PRESET.read_bytes())
        ctx = ROOT / '0/contexts/0'
        observed = {path: (ctx / path).read_text().strip() for path in
                    ('operations', 'targets/0/regions/0/start', 'targets/0/regions/0/end',
                     'monitoring_attrs/intervals/sample_us', 'monitoring_attrs/intervals/aggr_us',
                     'schemes/0/action', 'schemes/0/target_nid', 'schemes/0/filters/0/type',
                     'schemes/0/filters/0/matching')}
        region = preset().contexts[0].targets[0].regions[0]
        if (observed['operations'] != 'paddr' or observed['schemes/0/action'] != 'migrate_hot' or
                observed['schemes/0/target_nid'] != '0' or observed['schemes/0/filters/0/type'] != 'young' or
                observed['schemes/0/filters/0/matching'].lower() not in ('n', '0') or
                int(observed['targets/0/regions/0/start'], 0) != region.start or
                int(observed['targets/0/regions/0/end'], 0) != region.end):
            raise RuntimeError(f'DAMON preset readback mismatch: {observed}')
        checked(damon_fs.turn_damon_on(['0']))
        self.pid = worker_pid(self.pid_file)
        self.check()
        (self.output / 'damon_start.json').write_text(json.dumps(
            dict(pid=self.pid, settings=observed), indent=2) + '\n')

    def check(self):
        if (self.pid is None or self.pid <= 0 or self.state.read_text().strip() != 'on' or
                worker_pid(self.pid_file) != self.pid):
            raise RuntimeError('Owned DAMON worker is no longer running')

    def stop(self):
        if self.saved is None:
            return
        if self.state.exists() and self.state.read_text().strip() == 'on':
            self.check()
            checked(damon_fs.turn_damon_off(['0']))
        if any(p.read_text().strip() != 'off' for p in ROOT.glob('*/state')):
            raise RuntimeError('DAMON shutdown unconfirmed')
        checked(damon_fs.stage_kdamonds(self.saved))
        self.saved = None
        (self.output / 'damon_stop.json').write_text(json.dumps(
            dict(pid=self.pid, stopped=True, previous_configuration_restored=True)) + '\n')
