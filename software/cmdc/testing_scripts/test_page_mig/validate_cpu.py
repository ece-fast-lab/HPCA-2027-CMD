#!/usr/bin/env python3
"""Validate CPU migration from the database query snapshots."""
import argparse
import json
import sys
from pathlib import Path

from policy_evidence import policy_checks
from parse_log import parse_lines
from validate_dsa_timing import activity, settings


def validate(root, folder):
    meta = settings(root / 'run_metadata.txt')
    batch = meta['batch_size']
    profile = settings(folder / 'profile_metadata.txt')
    snap = parse_lines((folder / 'log_time.txt').read_text().splitlines(), 32)
    delta = (activity(folder / 'vmstat_after.txt')['pgmigrate_success'] -
             activity(folder / 'vmstat_loaded.txt')['pgmigrate_success'])
    states = [json.loads((folder / f'static_m5_{p}.json').read_text()) for p in ('loaded', 'after')]
    provider = json.loads((folder / 'copy_summary.json').read_text())
    policy = meta['policy']
    reason = {'static_m5': 'm5', 'damon': 'damon'}[policy]
    mode = meta['mode']
    unmap_count = int(snap.counters[f'cpu_{reason}_unmap_cnt'])
    checks = {
        'cpu_copy': mode in ('0', '16') and mode == profile['copy_mode'] and
            meta['copy_backend'] == profile['copy_backend'] == 'cpu' and
            policy == profile['policy'] and batch in ('1', '512'),
        'zero_provider_activity': provider['valid'] and not any(provider['delta'].values()),
        'complete_timing_frame': snap.metadata.get('version') == 2 and
            snap.metadata.get('status') == 'validated_frame' and not snap.metadata.get('warnings'),
        f'cpu_{reason}_active': all(int(snap.counters[f'cpu_{reason}_{stage}_cnt']) > 0
                             for stage in ('batch', 'unmap_prep', 'tlb_flush', 'cleanup')),
        'migration_success_grew': delta > 0 and int(snap.counters['offload_all_cnt']) > 0,
        'no_type2_completions': states[1]['csr']['35'] == states[0]['csr']['35'],
        'selectors': all(s['valid'] and s['cxl_offload_mode'] == mode and
                         s['outer_batch_size'] == batch for s in states),
    }
    if mode == '16':
        checks['split_unmap_cpu_512'] = (
            batch == '512' and policy == 'static_m5' and unmap_count > 0
            and meta['copy_schedule'] == profile['copy_schedule'] == 'split_unmap_cpu'
            and int(snap.counters['offload_issue_cnt']) == 0)
    checks.update(policy_checks(folder, policy, *states))
    return dict(policy=policy, passed=all(checks.values()), checks=checks, mode=int(mode), outer_batch=int(batch),
                unmap_stage_folios=unmap_count,
                system_pgmigrate_success_delta=delta)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root', type=Path)
    cli.add_argument('--result-dir', required=True, type=Path)
    args = cli.parse_args()
    report = validate(args.root, args.result_dir)
    (args.result_dir / 'timing_validation.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    sys.exit(0 if report['passed'] else 1)
