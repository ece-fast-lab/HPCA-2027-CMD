"""Record the mode-82 A+B counters around each workload while both producers are idle."""
import json
import os
from pathlib import Path
import sys


def record_options(folder, phase, mode, proc=Path('/proc')):
    if 'CMD_AE_TYPE2_MASK' not in os.environ:
        return
    expected = int(os.environ['CMD_AE_TYPE2_MASK']) if int(mode) == 82 else 0
    selector = proc/'type2_migrate_opts'
    if not selector.exists() and not expected:
        return
    mask = int(selector.read_text())
    if mask != expected:
        raise RuntimeError(f'{folder} expected Type2 mask {expected}, found {mask}')
    stats = dict((k, int(v)) for k, v in (line.split() for line in
                                         (proc/'type2_migrate_stats').read_text().splitlines()))
    keys = ('deferred_pages', 'light_batches')
    data = dict(mode=int(mode), mask=mask, counters=stats)
    if phase == 'after':
        before = json.loads((folder/'type2_before.json').read_text())
        if (before['mode'], before['mask']) != (int(mode), mask):
            raise RuntimeError(f'{folder} Type2 settings changed')
        data['delta'] = {k: stats[k] - before['counters'][k] for k in keys}
        data['valid'] = all((data['delta'][k] > 0 if mask & bit else data['delta'][k] == 0)
                            for bit, k in enumerate(keys, 1))
    (folder/f'type2_{phase}.json').write_text(json.dumps(data, indent=2)+'\n')
    if not data.get('valid', True):
        raise RuntimeError(f'{folder} unexpected Type2 counter deltas for mask {mask}: {data["delta"]}')


if __name__ == '__main__':
    record_options(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
