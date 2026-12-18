"""Calculate Figure 11's combined READ/UPDATE tail, preserving per-operation data."""
import csv
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import summarize

KEYS = ('backend','mode','outer_pages','database','workload')
FIELDS = (*KEYS, 'operation', 'skip20_samples', 'p99.99_us')


def read_rows(path):
    with path.open(newline='') as f:
        return list(csv.DictReader(f))


def pool_case(args):
    folder, recorded = args
    read = recorded['READ']
    workload = read['workload']
    rows = read_rows(folder/'latency_skip20.csv')
    if not any(r['operation']=='ALL' for r in rows):
        # Pool raw samples at the same time cutoff before computing the percentile.
        with TemporaryDirectory(prefix='cmdc-11-') as work:
            scratch = Path(work)
            for ending in ('.log', '.raw.log'):
                name = f'workload{workload}_qps55000_Run_0{ending}'
                (scratch/name).symlink_to((folder/name).resolve(strict=True))
            summarize.main(scratch, workload, pooled=True)
            rows = read_rows(scratch/'latency_skip20.csv')
    metrics = {r['operation']: r for r in rows}
    if len(rows) != len(metrics) or set(metrics) != set(recorded) | {'ALL'}:
        raise ValueError(f'{folder} unexpected operations')
    for op, old in recorded.items():
        for k, v in metrics[op].items():
            if v != old['skip20_samples' if k == 'samples' else k]:
                raise ValueError(f'{folder} {op} {k} changed since summary')
    pooled = metrics['ALL']
    if (pooled['workload'] != workload or
            int(pooled['samples']) != sum(int(r['skip20_samples']) for r in recorded.values())):
        raise ValueError(f'{folder} pooled sample count mismatch')
    return [*(read[k] for k in KEYS), 'ALL', pooled['samples'], pooled['p99.99_us']]


def collect(root, output):
    root = root.resolve()
    groups = {}
    for row in read_rows(root/'summary.csv'):
        folder = (root/row['case_dir']).resolve()
        if not folder.is_relative_to(root) or row['operation'] in groups.setdefault(folder, {}):
            raise ValueError(f'Invalid or duplicate case in {root}')
        groups[folder][row['operation']] = row
    if not groups:
        raise ValueError(f'{root} has no Figure 11 cases')
    with ProcessPoolExecutor(max_workers=min(6,len(groups))) as pool:
        records = list(pool.map(pool_case, groups.items()))
    with output.open('w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        writer.writerows(records)


if __name__ == '__main__':
    collect(Path(sys.argv[1]), Path(sys.argv[2]))
