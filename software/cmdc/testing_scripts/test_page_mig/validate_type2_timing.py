#!/usr/bin/env python3
"""Validate a Type2 CSR migration capture and reproduce its timing CSVs."""
import argparse
import json
from pathlib import Path
import re

from policy_evidence import policy_checks
from parse_log import ParseError, parse_lines, save_details, save_to_csv
from validate_dsa_timing import activity, settings


def validate(root, folder):
    meta = settings(root / 'run_metadata.txt')
    profile = settings(folder / 'profile_metadata.txt')
    snapshot = parse_lines((folder / 'log_time.txt').read_text().splitlines(), 32)
    save_to_csv(snapshot.counters, folder / 'log_time.csv')
    save_details(snapshot, folder / 'log_time_timing.csv')
    (folder / 'log_time_snapshot.json').write_text(json.dumps(snapshot.metadata, indent=2) + '\n')
    policy = meta['policy']
    reason = {'static_m5': 'm5', 'damon': 'damon'}[policy]
    prefix = f'cxl_{reason}_'
    n = lambda name: int(snapshot.counters[prefix + name])
    before, after = activity(folder/'migrate_copy_before.txt'), activity(folder/'migrate_copy_after.txt')
    delta = {key: after[key] - value for key, value in before.items()}
    tiny = int(snapshot.counters['offload_issue_too_small_cnt'])
    stages = ('batch', 'unmap_prep', 'unmap', 'tlb_flush', 'prepare', 'submit',
              'wait', 'release', 'remap', 'skipped_move', 'cleanup')
    total_host = sum(n(stage + '_accu') for stage in stages if stage != 'batch')
    mode = meta['mode']
    checks = {
        f'mode{mode}_{policy}': mode in ('66', '82') and profile['copy_mode'] == mode and
            policy == profile['policy'],
        'type2_completion_group_32': profile['completion_group_pages'] == meta['completion_group_pages'] == '32',
        'copy_summary_valid': json.loads((folder/'copy_summary.json').read_text())['valid'] is True,
        'profile_exit_zero': (folder/'profile_exit_status').read_text().strip() == '0',
        'version2_complete_frame': snapshot.metadata.get('format') == 'MIGRATE_TIMING' and
            snapshot.metadata.get('version') == 2 and snapshot.metadata.get('status') == 'validated_frame' and
            not snapshot.metadata.get('warnings'),
        'positive_type2_pages_match_global_delta': n('cxl_pages') == delta['cxl_pages'] > 0,
        'cpu_fallback_only_for_groups_below_four': n('prepare_failures') == n('fallback_batches') == tiny == delta['fallback_batches'] and
            n('cpu_pages') == n('fallback_pages') == delta['cpu_pages'] == delta['fallback_pages'] and
            tiny <= delta['fallback_pages'] <= 3*tiny,
        'no_dsa_or_copy_errors': n('dsa_pages') == n('copy_errors') == delta['dsa_pages'] == delta['copy_errors'] == 0,
        'global_counters_monotonic': all(value >= 0 for value in delta.values()),
        'wait_and_remap_accounting': n('wait_cnt') == n('cxl_pages') and n('remap_cnt') == n('cxl_pages') + n('cpu_pages'),
        'required_stage_samples_present': all(n(stage+'_cnt') > 0 and n(stage+'_accu') > 0
            for stage in stages if stage != 'skipped_move' and (stage != 'unmap' or mode != '66')),
        'host_stages_fit_batch_total': total_host <= n('batch_accu'),
    }
    if mode == '66':
        checks['unsplit_unmap'] = n('unmap_cnt') == 0
    if meta.get('benchmark') == 'mcd':
        lifecycle = json.loads((folder/'lifecycle_status.json').read_text())
        checks['memcached_server_released_after_drain'] = (
            lifecycle['valid'] and lifecycle['server_released'] and not lifecycle['errors'])
        for phase in ('load', 'query'):
            result = json.loads((folder/f'{phase}_validation.json').read_text())
            checks['memcached_complete_' + phase] = result['valid'] and result['successful_operations'] == 6_000_000
        checks['memcached_thread_and_rate_settings'] = (
            meta['client_threads'] == profile['client_threads'] == '6' and
            meta['qps'] == profile['qps'] == '55000' and profile['server_threads'] == '4')
    elif meta.get('benchmark') == 'tarantool':
        smoke = meta['smoke'] == '1'
        records, operations = (131072, 1100000) if smoke else (6_000_000, 6_000_000)
        workload = profile['workload']
        checks['tarantool_dataset_settings'] = (
            meta['smoke'] in ('0', '1') and meta['smoke'] == profile['smoke'] and
            meta['recordcount'] == profile['recordcount'] == str(records) and
            meta['operationcount'] == profile['operationcount'] == str(operations) and
            workload in ('au', 'cu') and (not smoke or workload == 'cu'))
        lifecycle = json.loads((folder/'lifecycle_status.json').read_text())
        checks['tarantool_server_released_after_drain'] = (
            lifecycle['valid'] and lifecycle['server_released'] and not lifecycle['errors'])
        for phase, expected in (('load', records), ('query', operations)):
            result = json.loads((folder/f'{phase}_validation.json').read_text())
            checks['tarantool_complete_' + phase] = result['valid'] and result['successful_operations'] == expected
        checks['tarantool_thread_and_rate_settings'] = (
            meta['client_threads'] == profile['client_threads'] == '8' and
            meta['qps'] == profile['qps'] == '55000')
        samples = json.loads((folder/'sample_validation.json').read_text())
        checks['tarantool_valid_samples_and_tuple_count'] = (
            samples['valid'] is True and samples['sample_count'] == 128 and
            samples['tuple_count'] == records and
            samples['unchanged_required'] is (workload == 'cu') and
            all(isinstance(samples[key], str) and re.fullmatch(r'[0-9a-f]{64}', samples[key]) is not None
                for key in ('loaded_sha256', 'after_sha256')))
        checks['tarantool_cu_samples_unchanged'] = (
            workload != 'cu' or samples['loaded_sha256'] == samples['after_sha256'])
    states = {}
    for phase in ('before', 'loaded', 'after'):
        state = json.loads((folder/f'static_m5_{phase}.json').read_text())
        states[phase] = state
        actual = settings(folder/f'migration_settings_{phase}.txt')
        checks['selectors_' + phase] = all(actual.get(key) == value for key, value in {
            'cxl_migrate_mode': '1', 'cxl_offload_mode': mode, 'offload_migrate_batch_size': meta['batch_size'],
            'copy_backend': 'cxl', 'completion_group_pages': '32'}.items())
        checks['idle_and_pair_buffer_' + phase] = (state['valid'] and all(state['csr'][key] == 0 for key in ('8','9','24','27')) and
            state['csr']['25'] == state['kernel_pair_buffer'] != 0 and
            state['csr']['65'] == state['kernel_hint_buffer'] != 0 and state['csr']['35'] == state['issued_copy_groups'])
    groups = states['after']['csr']['35'] - states['before']['csr']['35']
    checks['positive_hardware_completion_groups'] = groups > 0 and 4*groups <= n('cxl_pages') <= 32*groups
    checks.update(policy_checks(folder, policy, states['before'], states['after']))
    return {'result': str(folder), 'passed': all(checks.values()), 'checks': checks,
            'policy': policy, 'mode': int(mode), 'copy_backend': 'cxl', 'counter_prefix': prefix,
            'outer_batch': int(meta['batch_size']), 'completion_group_pages': 32, 'copy_delta': delta,
            'tiny_group_fallback_batches': tiny, 'hardware_completion_groups': groups,
            'average_pages_per_copy_group': n('cxl_pages')/groups if groups else None,
            'batch_total_seconds': n('batch_accu')/1e9, 'disjoint_host_stage_seconds': total_host/1e9,
            'stage_timings': [{'stage': stage, 'total_ns': n(stage+'_accu'), 'count': n(stage+'_cnt'),
                              'average_ns': n(stage+'_accu')/n(stage+'_cnt') if n(stage+'_cnt') else None}
                             for stage in stages],
            'limitations': 'Accounting and readiness checks do not establish full data integrity. '
            'Common stages include descheduling. Type2 uses physical PFN pairs and has no DSA streaming DMA mappings.'}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root', type=Path)
    cli.add_argument('--result-dir', type=Path, required=True)
    args = cli.parse_args()
    try:
        report = validate(args.root, args.result_dir)
    except (OSError, ValueError, KeyError, ParseError) as error:
        report = {'passed': False, 'error': str(error)}
    (args.result_dir/'timing_validation.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
