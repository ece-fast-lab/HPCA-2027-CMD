#!/usr/bin/env python3
"""Collect validated Redis migration waits once per run and p99.99 per operation."""
import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

# Figure 11 and experiment 9 use the same probe map keys and result units.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'software/cmdc/testing_scripts/test_page_mig'))
from migration_waits import blocking


def write_csv(path, fields, rows):
    tmp = path.with_suffix('.csv.tmp')
    with tmp.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def collect(root):
    latency, faults = [], []
    with (root / 'matrix.tsv').open() as stream:
        for row in csv.DictReader(stream, delimiter='\t'):
            if row['availability'] == 'unavailable_on_baseline' and row['case'] == 'type2-unmap':
                continue
            if row['availability'] != 'available':
                raise ValueError(f'Unexpected matrix row: {row}')
            key = {field: row[field] for field in ('case', 'mode', 'outer_pages', 'workload', 'iteration')}
            folder = root / row['case'] / ('rep-' + row['iteration']) / 'redis' / (row['workload'] + '_iter0')
            timing = json.loads((folder / 'timing_validation.json').read_text())
            if not timing['passed'] or (int(row['mode']), int(row['outer_pages'])) != (
                    int(timing['mode']), int(timing['outer_batch'])):
                raise ValueError(f'{folder}: migration validation failed or selectors differ')
            identity = json.loads((folder / 'redis_server_identity.json').read_text())
            shutdown = json.loads((folder / 'redis_shutdown.json').read_text())
            pid = identity['pid']
            log = (folder / 'fault.log').read_text()
            traced = re.findall(r'^Tracing page fault latency for PID (\d+) ', log, re.M)
            if traced != [str(pid)] or shutdown.get('pid') != pid or not shutdown['process_exit_confirmed']:
                raise ValueError(f'{folder}: probe and completed Redis run do not match')
            if re.search(r'(?:lost \d+ events|lost events|^ERROR:|^WARNING:.*(?:lost|attach))', log, re.I | re.M):
                raise ValueError(f'{folder}: tracer reported lost events or an error')
            count, mean, maximum = blocking(folder)
            path = str(folder.relative_to(root))
            faults.append(dict(**key, redis_pid=pid, completed_waits=count, mean_wait_us=mean,
                               max_wait_us=maximum, case_dir=path))
            with (folder / 'latency_skip20.csv').open() as source:
                parsed = list(csv.DictReader(source))
            expected = {'READ', 'UPDATE'} if row['workload'] == 'au' else {'READ'}
            if not any(r['operation'] == 'ALL' for r in parsed):
                # Captures from the earlier runner have only per-operation percentiles.
                summarizer = Path(__file__).resolve().parents[2] / 'software/cmdc/testing_scripts/test_page_mig/summarize.py'
                subprocess.run([sys.executable, summarizer, folder, row['workload'], '--pooled'], check=True)
                with (folder / 'latency_skip20.csv').open() as source:
                    parsed = list(csv.DictReader(source))
            expected.add('ALL')
            if (len(parsed) != len(expected) or {r['operation'] for r in parsed} != expected
                    or any(r['workload'] != row['workload'] or int(r['samples']) <= 0 for r in parsed)):
                raise ValueError(f'{folder}: missing or unexpected YCSB operations')
            for metric in parsed:
                latency.append(dict(**key, operation=metric['operation'], skip20_samples=metric['samples'],
                                    throughput_ops_s=metric['throughput_ops_s'],
                                    p99_99_us=metric['p99.99_us'], case_dir=path))
    if not faults:
        raise ValueError('empty experiment matrix')
    write_csv(root / 'faults.csv', list(faults[0]), faults)
    write_csv(root / 'latency.csv', list(latency[0]), latency)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('result_root', type=Path)
    collect(cli.parse_args().result_root)
