#!/usr/bin/env python3
"""Collect measured latency and blocking data using the planned case order."""
import csv
import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'software/cmdc/testing_scripts/test_page_mig'))
from migration_waits import blocking


def main(root):
    rows = []
    with (root / 'matrix.tsv').open() as stream:
        for case in csv.DictReader(stream, delimiter='\t'):
            db = case['database']
            folder = (root / case['backend'] / ('batch-' + case['outer_pages']) /
                      ('mcd' if db == 'memcached' else db) / (case['workload'] + '_iter0'))
            timing = json.loads((folder / 'timing_validation.json').read_text())
            if not timing['passed']:
                raise ValueError(f'{folder}: failed timing validation')
            faults = blocking(folder)
            with (folder / 'latency_skip20.csv').open() as latencies:
                for metric in csv.DictReader(latencies):
                    if metric['operation'] == 'ALL':
                        continue  # The launcher exports the pooled metrics separately.
                    rows.append([case['backend'], case['mode'], case['outer_pages'], db,
                                 *[metric[k] for k in ('workload', 'operation', 'samples', 'throughput_ops_s',
                                                       'p99_us', 'p99.9_us', 'p99.99_us', 'p99.999_us')],
                                 *faults, folder.relative_to(root)])
    tmp = root / 'summary.csv.tmp'
    with tmp.open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['backend','mode','outer_pages','database','workload','operation','skip20_samples',
                         'throughput_ops_s','p99_us','p99.9_us','p99.99_us','p99.999_us',
                         'blocking_count','blocking_mean_us','blocking_max_us','case_dir'])
        writer.writerows(rows)
    tmp.replace(root / 'summary.csv')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
