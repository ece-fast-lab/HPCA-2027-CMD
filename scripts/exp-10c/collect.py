#!/usr/bin/env python3
"""Collect migration-call microseconds per successful base page for experiment 10c."""
import argparse
import csv
import io
import json
from pathlib import Path
import re
import sys

LIB = Path(__file__).resolve().parents[2] / 'software/cmdc/testing_scripts/test_page_mig'
sys.path.insert(0, str(LIB))
from parse_log import parse_lines
from mcd_dsa_profile import manager_drained
from validate_dsa_timing import activity

CASES = {'ucr-1': (0, 1), 'ucr-512': (0, 512), 'type2-both-opt-512': (82, 512)}
# Graph name, GAPBS trials, expected graph banner.
GRAPHS = {
    'bc': ('twitter.sg', 15, '61578415 nodes and 1468364884 directed edges'),
    'bfs': ('urand_u27_k15.sg', 100, '134217728 nodes and 2013265699 undirected edges'),
    'cc': ('urand_u27_k15.sg', 50, '134217728 nodes and 2013265699 undirected edges'),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def validate_graph(text, bench):
    _, trials, banner = GRAPHS[bench]
    require(banner in text and text.count('Trial Time:') == trials and text.count('Average Time:') == 1,
            f'{bench}: graph identity or completed trial count differs from archive')


def per_page(ns, pages):
    require(ns > 0 and pages > 0, 'no completed migration measurement')
    return ns / pages / 1000


def measure(folder, case, bench):
    mode, batch = CASES[case]
    read = lambda name: (folder / name).read_text()
    validate_graph(read('output.log'), bench)
    lifecycle = json.loads(read('lifecycle.json'))
    require((lifecycle['case'], lifecycle['benchmark']) == (case, bench) and
            lifecycle['graph_exit'] == lifecycle['manager_exit'] == 0 and
            manager_drained(read('manager.log')), 'incomplete graph or manager shutdown')
    for phase, mems in [('before', '0,2'), ('released', '0,2'), ('after', '0,2')]:
        state = json.loads(read(f'placement_{phase}.json'))
        require(state['effective_mems'] == mems and state['effective_cpus'] == '0-19' and
                state['demotion_enabled'] in ('true', '1') and state['numa_balancing'] == '0',
                f'{phase}: unexpected placement or policy')
    log = read('log_time.txt')
    snapshot = parse_lines(log.splitlines(), 32)
    require(snapshot.metadata['status'] == 'validated_frame' and snapshot.metadata['version'] == 2,
            'expected a complete kernel version-2 timing frame')
    counters = snapshot.counters
    pages = counters['offload_all_cnt']
    ns = counters['offload_all_accu']
    helper = re.findall(r'\bmigration calls=(\d+) bytes=(\d+) ns=(\d+)', log)
    require(len(helper) == 1 and int(helper[0][0]) > 0 and int(helper[0][1]) == pages * 4096,
            'successful-page denominator differs from the static_m5 helper')
    states = [json.loads(read(f'static_m5_{p}.json')) for p in ('before','after')]
    require(all(s['valid'] and s['cxl_offload_mode'] == str(mode) and s['outer_batch_size'] == str(batch)
                for s in states), 'copy selector or FPGA idle check failed')
    require(states[1]['csr']['3'] > states[0]['csr']['3'], 'tracker supplied no addresses')
    groups = states[1]['csr']['35'] - states[0]['csr']['35']
    before, after = [activity(folder / f'migrate_copy_{p}.txt') for p in ('before', 'after')]
    delta = {k: after[k] - before[k] for k in before}
    backend = 'cxl' if mode == 82 else 'cpu'
    active = [k for k, v in counters.items() if k.endswith('_batch_cnt') and
              k.split('_')[0] in ('cpu', 'cxl', 'dsa') and v]
    require(active == [f'{backend}_m5_batch_cnt'], 'unexpected active migration policy/backend')
    if mode == 82:
        copied = delta['cxl_pages']
        tiny = counters['offload_issue_too_small_cnt']
        require(groups > 0 and 4*groups <= copied <= 32*groups and copied == counters['cxl_m5_cxl_pages']
                and delta['fallback_batches'] == tiny and delta['fallback_pages'] == delta['cpu_pages']
                and tiny <= delta['cpu_pages'] <= 3*tiny and delta['dsa_pages'] == delta['copy_errors'] == 0,
                'Type2 hardware completion or small-group fallback accounting failed')
    else:
        require(groups == 0 and all(v == 0 for v in delta.values()), 'unexpected offload in CPU case')
    return {'case': case, 'benchmark': bench, 'migration_call_us_per_page': f'{per_page(ns, pages):.6f}'}


def collect(root):
    with (root / 'matrix.tsv').open() as f:
        rows = list(csv.DictReader(f, delimiter='\t'))
    keys = [(row['case'], row['benchmark']) for row in rows]
    require(keys and len(keys) == len(set(keys)), 'empty or duplicate cases')
    results = [measure(root / case / bench, case, bench) for case, bench in keys]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(results[0]))
    writer.writeheader()
    writer.writerows(results)
    temp = root / 'migration_per_page.csv.tmp'
    temp.write_text(buffer.getvalue())
    temp.replace(root / 'migration_per_page.csv')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('sweep', type=Path)
    collect(cli.parse_args().sweep)
