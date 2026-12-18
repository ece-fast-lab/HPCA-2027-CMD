"""Check the archived status and tracker evidence for the selected policy."""
import json


def policy_checks(folder, policy, before, after):
    if policy == 'static_m5':
        return {'manager_exit_zero': (folder / 'manager_exit_status').read_text().strip() == '0',
                'tracker_produced_pfns': after['csr']['3'] > before['csr']['3']}
    if policy != 'damon':
        raise ValueError(f'Unknown policy {policy}')
    start = json.loads((folder / 'damon_start.json').read_text())
    stop = json.loads((folder / 'damon_stop.json').read_text())
    config = start['settings']
    return {'damon_promotion_to_node0': config['operations'] == 'paddr' and
                config['schemes/0/action'] == 'migrate_hot' and config['schemes/0/target_nid'] == '0',
            'damon_worker_stopped': start['pid'] == stop['pid'] > 0 and stop['stopped'] and
                stop['previous_configuration_restored'],
            'm5_tracker_idle': after['csr']['3'] == before['csr']['3']}
