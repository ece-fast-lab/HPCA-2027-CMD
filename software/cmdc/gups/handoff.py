"""Serialize GUPS with the rest of CMD-C and switch only drained, known helpers."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from observations import MGLRU
from setup_m5_dsa import check_idle, module_info, validate_module
from sweep_runtime import lock, manager_drained, require, save

HERE = Path(__file__).resolve().parent
AE = HERE.parents[2]
RELEASE = '6.11.0-mig-offload-no-dbg-snc-type2-ab'
STANDARD = AE/'software/kernel-helpers'/RELEASE/'page_migrate.ko'
PRIVATE = AE/'build/exp-10d/page_migrate.ko'
MODULE = Path('/sys/module/page_migrate')
PROGRESS = Path('/proc/cxl_migrate_progress')
CHECK = HERE/'testing_scripts/test_page_mig/check_static_m5.py'
CAMPAIGN = Path('/run/lock/hpca2027-cmd-ae-rerun.lock')


def campaign_lock(fd):
    if fd is None:
        return lock(CAMPAIGN.name)
    # flock operates on an open file description. Keep the parent's lock
    # throughout the sweep, including the module transitions.
    require(os.path.samestat(os.fstat(fd), CAMPAIGN.stat()), 'wrong campaign lock descriptor')
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return os.fdopen(fd, 'a')


def check_helpers():
    expected = './'+str(STANDARD.relative_to(AE/'software'))
    digest, = [line.split('  ',1)[0] for line in (AE/'software/SHA256SUMS').read_text().splitlines()
               if line.endswith('  '+expected)]
    require(hashlib.sha256(STANDARD.read_bytes()).hexdigest()==digest, 'standard helper checksum mismatch')
    versions = [module_info(path, 'srcversion') for path in (STANDARD, PRIVATE)]
    require(all(versions) and len(set(versions))==2, 'expected distinct standard and GUPS helpers')
    for path in (STANDARD, PRIVATE):
        require(module_info(path, 'vermagic').split()[0]==RELEASE, f'wrong kernel for {path}')
    if not MODULE.exists():
        require(not PROGRESS.exists(), 'unexpected progress endpoint')
        return None
    path = PRIVATE if PROGRESS.is_file() else STANDARD
    validate_module(path, RELEASE)
    return path


def idle_report(path):
    validate_module(path, RELEASE)
    report = json.loads(subprocess.check_output(
        [sys.executable, '-B', CHECK, '--require-idle', '--mode', '82', '--batch-size', '512',
         '--module-path', path]))
    require(report['valid'] and not report['errors'] and report['csr']['35']==report['issued_copy_groups']
            and not any(report['csr'][i] for i in ('8','9','24','27')), 'unconfirmed Type2 drain')
    return report


def remove_helper(path, expected, idle_workloads):
    idle_workloads()
    check_idle()
    require(check_helpers()==path and idle_report(path)==expected, 'helper or FPGA state changed')
    require((MODULE/'refcnt').read_text().strip()=='0' and not list((MODULE/'holders').iterdir()),
            'page_migrate still in use')
    subprocess.run(['rmmod','page_migrate'], check=True)
    require(not MODULE.exists() and not PROGRESS.exists(), 'page_migrate removal failed')


def graph_report(root):
    group = root.parent.parent/'exp-10c'
    entry = json.loads((group/'completed.json').read_text())
    sweep = group/entry['sweep']
    require(sweep.parent==group and sweep.name.startswith('sweep-') and entry['cases']==9,
            'expected a completed nine-case 10c sweep before GUPS')
    case = sweep/'type2-both-opt-512/cc'
    require(manager_drained((case/'manager.log').read_text())
            and json.loads((case/'lifecycle.json').read_text())['manager_exit']==0, '10c manager did not drain')
    return json.loads((case/'static_m5_after.json').read_text())


def prepare(root, integrated, idle_workloads):
    with lock('page_mig_testing.lock'), lock('m5_manager.lock'):
        idle_workloads()
        check_idle()
        loaded = check_helpers()
        if loaded == STANDARD:
            # During a combined pass demand an exact match with the last CC
            # snapshot. A standalone handoff also checks two live snapshots.
            before = graph_report(root) if integrated else idle_report(STANDARD)
            save(root/'before-helper.json', before)
            remove_helper(STANDARD, before, idle_workloads)
        restore = STANDARD if integrated else loaded
        info = dict(restore=str(restore) if restore else None, integrated=integrated)
        save(root/'helper.json', info)
        return restore


def finish(root, restore, idle_workloads):
    with lock('page_mig_testing.lock'), lock('m5_manager.lock'):
        idle_workloads()
        check_idle()
        expected = json.loads((root/'final-idle.json').read_text())
        require(check_helpers()==PRIVATE and idle_report(PRIVATE)==expected, 'GUPS helper did not drain')
        if restore != PRIVATE:
            remove_helper(PRIVATE, expected, idle_workloads)
        if restore == STANDARD:
            subprocess.run(['insmod', STANDARD], check=True)
            after = idle_report(STANDARD)
            require(after['csr']==expected['csr'], 'FPGA state changed during helper restoration')
            save(root/'restored-idle.json', after)
        require(check_helpers()==restore, 'unexpected final helper')
        save(root/'cleanup.json', dict(restored=str(restore) if restore else None,
             groups_drained=expected['issued_copy_groups'], loaded_after=MODULE.exists(),
             mglru=MGLRU.read_text().strip()))
