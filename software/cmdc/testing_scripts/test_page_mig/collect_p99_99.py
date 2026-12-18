#!/usr/bin/env python3
"""Write the measured p99.99 in microseconds, one row per workload and case."""
import argparse
import csv
import json
import math
from pathlib import Path


def settings(path):
    return dict(line.split('=', 1) for line in path.read_text().splitlines() if '=' in line)


def read_case(root, row):
    case, policy, db, workload = (row[k] for k in ('case', 'policy', 'database', 'workload'))
    bench = {'redis': 'redis', 'memcached': 'mcd', 'tarantool': 'tarantool'}[db]
    selector = {'m5': 'static_m5', 'damon': 'damon'}[policy]
    folder = root / case / policy / bench / (workload + '_iter0')
    meta = settings(folder / 'profile_metadata.txt')
    def report(name):
        return json.loads((folder / name).read_text())
    if bench == 'redis' and 'benchmark' not in meta:
        meta['benchmark'] = settings(folder.parent / 'run_metadata.txt')['benchmark']
    timing = report('timing_validation.json')
    if (not timing['passed'] or timing['policy'] != selector or str(timing['mode']) != row['mode'] or
            str(timing['outer_batch']) != row['outer_pages'] or
            (meta['policy'], meta['benchmark'], meta['workload'], meta['copy_mode'], meta['qps']) !=
            (selector, bench, workload, row['mode'], '55000')):
        raise ValueError(f'{folder}: policy, backend or database validation failed')
    if bench == 'redis':
        owner = report('redis_server_identity.json')
        shutdown = report('redis_shutdown.json')
        if (shutdown['policy'] != selector or not shutdown['policy_stopped'] or
                not shutdown['process_exit_confirmed'] or shutdown['pid'] != owner['pid']):
            raise ValueError(f'{folder}: Redis shutdown unconfirmed')
        validations = ['ycsb_validation.json']
    else:
        lifecycle = report('lifecycle_status.json')
        if not lifecycle['valid'] or lifecycle['errors'] or not lifecycle['server_released']:
            raise ValueError(f'{folder}: database shutdown unconfirmed')
        validations = ['load_validation.json', 'query_validation.json']
    for filename in validations:
        outcome = report(filename)
        if not outcome['valid'] or outcome['successful_operations'] != 6_000_000:
            raise ValueError(f'{folder}: incomplete {filename}')
    with (folder / 'latency_skip20.csv').open() as stream:
        rows = list(csv.DictReader(stream))
    metrics = {r['operation']: r for r in rows}
    required = {'ALL', 'READ', 'UPDATE'} if workload == 'au' else {'ALL', 'READ'}
    if len(rows) != len(required) or set(metrics) != required or any(
            r['workload'] != workload or int(r['samples']) <= 0 or
            not math.isfinite(float(r['p99.99_us'])) or float(r['p99.99_us']) < 0 for r in rows):
        raise ValueError(f'{folder}: invalid p99.99 samples')
    if int(metrics['ALL']['samples']) != sum(int(metrics[k]['samples']) for k in required - {'ALL'}):
        raise ValueError(f'{folder}: pooled count differs from the operation counts')
    return dict(**row, samples=metrics['ALL']['samples'], p99_99_us=metrics['ALL']['p99.99_us'],
                read_p99_99_us=metrics['READ']['p99.99_us'],
                update_p99_99_us=metrics.get('UPDATE', {}).get('p99.99_us', ''),
                throughput_ops_s=metrics['ALL']['throughput_ops_s'], case_dir=str(folder.relative_to(root)))


def collect(root):
    with (root / 'matrix.tsv').open() as f:
        results = [read_case(root, r) for r in csv.DictReader(f, delimiter='\t')]
    if not results or len({r['case_dir'] for r in results}) != len(results):
        raise ValueError('matrix is empty or contains duplicate cases')
    path = root / 'p99_99.csv.tmp'
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)
    path.replace(root / 'p99_99.csv')


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('sweep', type=Path)
    collect(cli.parse_args().sweep)
