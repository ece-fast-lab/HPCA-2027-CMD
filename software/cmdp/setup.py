"""Inspect or prepare SPR4 for CMD-P."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import argparse
import errno
import fcntl
import json
import os
import signal
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo
from datetime import datetime

import cmdp_host as hw
import scaling

AE = Path(__file__).resolve().parents[2]
BUILD = AE / 'build/cmdp'
IDLE = 0x5750010249000000
BOOT = Path('/proc/sys/kernel/random/boot_id')
KERNEL = '6.11.0-mig-offload-no-dbg-snc-cxl-node-1fe7335b4'
CURRENT_KERNEL = '6.11.0-mig-offload-no-dbg-snc-type2-ab'
CPU = 16
MODULES = {'buff_test': (1, 8 << 30), 'cmdp_local': (0, 1 << 30)}


def set_text(path, value, evidence):
    old = path.read_text().strip()
    if old == value:
        return
    path.write_text(value)
    deadline = time.monotonic() + 3
    while path.read_text().strip() != value and time.monotonic() < deadline:
        time.sleep(.01)
    actual = path.read_text().strip()
    evidence.action(path=str(path), before=old, requested=value, after=actual)
    hw.require(actual == value, f'Readback mismatch at {path}.')


def lock_core_frequency(evidence):
    base = Path('/sys/devices/system/cpu/cpufreq')
    set_text(base / 'boost', '0', evidence)
    for policy in sorted(base.glob('policy*')):
        set_text(policy / 'scaling_governor', 'userspace', evidence)
        if int((policy / 'scaling_min_freq').read_text()) > 2000000:
            set_text(policy / 'scaling_min_freq', '2000000', evidence)
        for name in ('scaling_max_freq', 'scaling_min_freq', 'scaling_setspeed'):
            set_text(policy / name, '2000000', evidence)
    return hw.require_core_clock()


def configure_cpus(evidence):
    lock_core_frequency(evidence)
    for cpu in hw.online_cpus():
        for reg in (0x1a4, 0x620, 0xc8b):
            old = hw.msr(cpu, reg)
            if reg == 0x1a4:
                want = old | hw.HWPF_MASK
            elif reg == 0x620:
                want = 0x817
            else:
                if old & 0x7ff == 0x7ff:
                    continue
                want = old | 0x7ff
            if want == old:
                continue
            actual = hw.msr(cpu, reg, want)
            evidence.action(cpu=cpu, msr=hex(reg), before=hex(old), requested=hex(want), after=hex(actual))
            hw.require(actual == want if reg != 0xc8b else
                       actual & 0x7ff == 0x7ff and actual & ~0x7ff == old & ~0x7ff,
                       f'MSR {hex(reg)} readback mismatch on CPU {cpu}.')


def select_buffer_node(node, check, evidence):
    old = hw.selected_buffer_node()
    if old is None or old == node:
        return
    hw.require(not check, f'Kernel CXL buffer selector is {old}, expected {node}. Run setup before opening /proc/hint_buf.')
    try:
        hw.CXL_BUFFER_NODE.write_text(f'{node}\n')
    except OSError as exc:
        if exc.errno == errno.EBUSY:
            raise hw.SetupError(f'Type2 buffers already allocated on node {old}. Select node {node} after a fresh boot.') from exc
        raise
    actual = hw.selected_buffer_node()
    hw.require(actual == node, f'Kernel CXL buffer selector read back {actual}, expected {node}.')
    evidence.action(cxl_buffer_node_before=old, cxl_buffer_node_after=actual)


def configure_hint_mtrr(evidence, source, hint):
    text = Path('/proc/mtrr').read_text()
    present = hw.hint_mtrr_present(hw.parse_mtrr(text), source, hint)
    if present:
        evidence.action(hint_mtrr='reused without increasing reference count', hint_base=hex(hint))
    else:
        request = f'base={hex(hint)} size=0x2000 type=uncachable\n'
        evidence.action(hint_mtrr='adding', request=request.strip(), before=text)
        with open('/proc/mtrr', 'w') as stream:
            stream.write(request)
        hw.require(hw.hint_mtrr_present(hw.parse_mtrr(Path('/proc/mtrr').read_text()), source, hint),
                   'Hint MTRR did not read back correctly.')


def sweep_dir(exp):
    # A launcher supplies an existing iteration directory. Standalone commands
    # retain their original location even when run outside the artifact root.
    base = AE / 'results'
    if 'CMD_AE_RESULTS' in os.environ:
        base = Path(os.environ.get('CMD_AE_OUTPUT_DIR', base))
        folder = Path(os.environ['CMD_AE_RESULTS']).resolve(strict=True)
        panel = folder / ('exp-' + exp)
        hw.require(folder.parent.parent == base.resolve() and folder.parent.name.startswith('cmdp-rerun-')
                   and folder.name.startswith('iteration-') and folder.name.removeprefix('iteration-').isdigit()
                   and panel.is_dir() and not panel.is_symlink(),
                   'Invalid CMD-P campaign output directory')
        base = folder
    return new_dir(base / ('exp-' + exp))


def new_dir(parent):
    parent.mkdir(parents=True, exist_ok=True)
    prefix = datetime.now(ZoneInfo('America/Chicago')).strftime('sweep-%Y%m%dT%H%M%S%z-')
    folder = Path(tempfile.mkdtemp(dir=parent, prefix=prefix))
    folder.chmod(0o755)
    return folder


def topology(cxl_only=False):
    root = hw.NODE_SYSFS
    supported = (KERNEL, CURRENT_KERNEL)
    hw.require(os.uname().release in supported, f'Expected one of {supported}')
    hw.require((root / 'online').read_text().strip() == '0-1'
               and (root / 'node0/cpulist').read_text().strip() == '0-31'
               and not (root / 'node1/cpulist').read_text().strip(),
               'CMD-P requires SNC off, CPUs 0-31 on node 0 and CPU-less CXL on node 1')
    hw.require(hw.selected_buffer_node() is not None, 'Missing /proc/cxl_buffer_node')
    hw.require('avx512f' in Path('/proc/cpuinfo').read_text(), 'AVX-512F required')
    for name in ('cxl_migrate_mode', 'cxl_offload_mode'):
        hw.require(int((Path('/proc') / name).read_text()) == 0, f'Disable migration first ({name})')


def parameters(name):
    path = Path('/sys/module') / name / 'parameters'
    if not path.exists():
        return None
    return tuple(int((path / key).read_text()) for key in ('memory_node', 'buffer_size'))


def modules(cxl_only):
    return {'buff_test': MODULES['buff_test']} if cxl_only else MODULES


def verify_sources(cxl_only=False, llvm=False):
    """Check the command paths and input metadata without reading unrelated datasets."""
    prefixes = {
        'scripts': ('./exp-12', './exp-13', './exp-14', './setup/', './run_cmdp.py',
                    './run_cmdc.py'),
        'software': ('./cmdp/', './evaluation/'),
        'assets': ('./cmdp/',),
    }
    if llvm:
        prefixes['scripts'] += ('./run_cmdp_llvm.py',)
        prefixes['software'] += ('./cmdp_llvm/',)
    covered = set()
    for tree, names in prefixes.items():
        base = AE / tree
        for line in (base / 'SHA256SUMS').read_text().splitlines():
            digest, name = line.split('  ', 1)
            if not name.startswith(names):
                continue
            hw.require(hw.sha256(base / name) == digest, f'CMD-P source mismatch at {tree}/{name}')
            covered.add((base / name).relative_to(AE).as_posix())
    required = {'software/cmdp/benchmark.cpp', 'software/cmdp/runner.py',
                'scripts/setup/cmdp/build-cmdp.sh', 'scripts/setup/common/stage-helpers.py',
                'software/evaluation/cmdp_results.py', 'software/evaluation/cmdc_notify.py',
                'assets/cmdp/inputs.json', 'assets/cmdp/fid1.programmer.json'}
    if cxl_only:
        required.update({'scripts/setup/cmdp/build-cmdp-apps.sh',
                         'scripts/exp-14a/run.sh', 'scripts/exp-14b/run.sh',
                         'software/cmdp/apps/hnswlib/wppp_lead.h', 'software/cmdp/apps/hnswlib/hnswalg.h',
                         'software/cmdp/apps/team.hpp', 'software/cmdp/scaling.py',
                         'software/cmdp/apps/application.cpp', 'software/cmdp/app_runner.py',
                         'software/cmdp/app_validate.py'})
    if llvm:
        required.update({'scripts/run_cmdp_llvm.py', 'software/cmdp_llvm/build.sh',
                         'software/cmdp_llvm/device/kernels.cpp', 'software/cmdp_llvm/pass/CmdPPass.cpp'})
    hw.require(required <= covered, f'Incomplete CMD-P manifests. Missing {sorted(required-covered)}')


def build(cxl_only=False):
    verify_sources(cxl_only)
    args = ['bash', str(AE / 'scripts/setup/cmdp/build-cmdp.sh')]
    if any(parameters(name) is None for name in modules(cxl_only)):
        args.append('--modules')
    subprocess.run(args, check=True)


def ensure_modules(apply, evidence, cxl_only=False):
    for name, expected in modules(cxl_only).items():
        actual = parameters(name)
        if actual is None and apply and not Path('/proc', name).exists():
            mod = BUILD / 'kmod' / os.uname().release / (name + '.ko')
            hw.require(hw.command(['modinfo', '-F', 'name', str(mod)]).strip() == name and
                       hw.command(['modinfo', '-F', 'vermagic', str(mod)]).split()[0] == os.uname().release,
                       f'Wrong module for {name}')
            evidence.action(load=name, sha256=hw.sha256(mod))
            hw.command(['insmod', str(mod), f'memory_node={expected[0]}', f'buffer_size={expected[1]}'])
        else:
            evidence.action(reuse=name, parameters=actual)
        hw.require(parameters(name) == expected and Path('/proc', name).exists(),
                   f'{name} requires (NUMA node, bytes) {expected}. Found {parameters(name)}. '
                   'No module is automatically unloaded.')


def placement(cxl_only=False):
    source, hint = (hw.proc_pa(n) for n in ('buff_test', 'hint_buf'))
    hw.validate_addresses(source, hint)
    cxl = hw.physical_buffer_placement(source, hint, 1)
    if cxl_only:
        return dict(source_pa=source, hint_pa=hint, cxl=cxl)
    local = hw.proc_pa('cmdp_local')
    hw.require(local and local % 4096 == 0, 'Invalid local arena address')
    dram = hw.physical_buffer_placement(local, None, 0, 1 << 30)
    return dict(local_pa=local, source_pa=source, hint_pa=hint, local=dram, cxl=cxl)


def prefetch_values():
    return {cpu: hw.msr(cpu, 0x1a4) for cpu in hw.online_cpus()}


def restore_prefetch(values):
    for cpu, target in values.items():
        if hw.msr(cpu, 0x1a4) != target:
            hw.require(hw.msr(cpu, 0x1a4, target) == target, f'MSR 0x1a4 failed on CPU {cpu}')
    hw.require(prefetch_values() == values, 'Hardware prefetcher readback mismatch')


def prefetch(on):
    targets = {c: v & ~hw.HWPF_MASK if on else v | hw.HWPF_MASK for c, v in prefetch_values().items()}
    restore_prefetch(targets)
    return targets


def check_idle(bar):
    hw.require(hw.reg_read(bar, 95) == IDLE, 'Expected 2 GiB N+9 CMD-P with no sticky errors or reads')
    hw.require(hw.reg_read(bar, 18) == hw.reg_read(bar, 60) == 0 and
               hw.reg_read(bar, 68) & 0x1ff07 == 5, 'Push or translation engine is busy')


@contextmanager
def exclusive(cxl_only=False):
    hw.check_host()
    topology(cxl_only)
    with hw.machine_lock(), ExitStack() as stack:
        for name in ('page_mig_testing.lock', 'm5_manager.lock'):
            lock = stack.enter_context(open(Path('/run/lock') / name, 'a'))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        hw.require_no_users()
        yield


@contextmanager
def prepare(directory, apply, restore=False, cxl_only=False, *, fid1=False):
    evidence = hw.Evidence(directory)
    for name, pair in modules(cxl_only).items():
        hw.require(parameters(name) in (None, pair), f'Existing {name} is on the wrong node or size')
    select_buffer_node(1, not apply, evidence)  # Must precede every hint-buffer open.
    if apply:
        if any(not Path(f'/dev/cpu/{c}/msr').exists() for c in hw.online_cpus()):
            hw.command(['modprobe', 'msr'])
        old = hw.pci_command()
        if not old & 2:
            hw.require(hw.pci_command(old | 2) == old | 2, 'PCI memory decode failed')
    with hw.bar_mapping(writable=apply) as bar:
        check_idle(bar)
        if fid1:
            hw.require(hw.reg_read(bar, 105) == scaling.SIGNATURE,
                       'Expected the programmed FID1 image in idle VA mode')
        hw.wait_quiet(bar)
        previous = prefetch_values()
        try:
            before = hw.snapshot(bar)
            evidence.save('before.json', before)
            hw.require(before['clock_advances'] and 'Cache+ IO+ Mem+' in before['pci_function0'],
                       'Check CXL enumeration and FPGA clock')
            ensure_modules(apply, evidence, cxl_only)
            buffers = placement(cxl_only)
            if apply:
                configure_cpus(evidence)
                source, hint = buffers['source_pa'], buffers['hint_pa']
                configure_hint_mtrr(evidence, source, hint)
                expected = hw.expected_csrs(source, hint)
                if any(hw.reg_read(bar, reg) != value for reg, value in expected.items()):
                    for reg, value in expected.items():
                        hw.reg_write(bar, reg, value)
                    try:
                        hw.reg_write(bar, 18, 1)
                        time.sleep(.1)
                    finally:
                        hw.reg_write(bar, 18, 0)
                    evidence.action(csr_setup=expected)
            state = hw.snapshot(bar)
            evidence.save('after.json', state)
            checks = hw.configuration_checks(state)
            hw.require_checks(checks)
            check_idle(bar)
            hw.require_no_users()
            evidence.save('report.json', dict(status='PASS', checks=checks, placement=buffers,
                                              boot_id=state['boot_id'], selector=hw.selected_buffer_node()))
            yield bar, buffers
        finally:
            if restore:
                restore_prefetch(previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    for action in ('plan', 'inspect', 'apply', 'check'):
        actions.add_argument('--' + action, action='store_true')
    parser.add_argument('--cxl-only', action='store_true',
                        help='Figure 14 setup on the current or reference kernel, without cmdp_local')
    args = parser.parse_args()
    selected = modules(args.cxl_only)
    if not (args.inspect or args.apply or args.check):
        print(json.dumps(dict(kernel=[KERNEL, CURRENT_KERNEL],
                              modules=selected, cpu=0 if args.cxl_only else CPU, cpu_khz=2000000,
                              cxl_buffer_node=1, starts_workload=False)))
        return
    if args.inspect:
        topology(args.cxl_only)
        print(json.dumps(dict(selector=hw.selected_buffer_node(), boot=BOOT.read_text().strip(),
                              modules={m: parameters(m) for m in selected})))
        return
    signal.signal(signal.SIGTERM, hw.interrupt)
    with exclusive(args.cxl_only):
        if args.apply:
            build(args.cxl_only)
        root = new_dir(AE / 'results/cmdp-setup')
        print(root, flush=True)
        with prepare(root / 'setup', args.apply, cxl_only=args.cxl_only):
            arenas = 'CXL' if args.cxl_only else 'DRAM and CXL'
            print(f'PASS 2 GHz, HWPF off, contiguous {arenas}, idle CMD-P')


if __name__ == '__main__':
    main()
