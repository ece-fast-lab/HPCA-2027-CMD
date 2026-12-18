#!/usr/bin/env python3
"""Prepare SPR4 for static_m5 tracking with CPU, Type2 or DSA migration."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile

import cpu_frequency
import static_m5_mmio

SETUP = Path(__file__).resolve().parent
AE = SETUP.parents[2]
REPO = AE / 'software/cmdc'
BUILD = AE / 'build/cmdc'
CHUNK = 32
HELPER_CAP = 2048
PCM = AE/'software/pcm/pcm-memory-daemon'


def backend_name(mode):
    return {0: 'cpu', 16: 'cpu', 66: 'cxl', 82: 'cxl', 4: 'dsa', 84: 'dsa'}[mode]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return Path(path).read_text().strip()


def run(command, check=True, **kwargs):
    return subprocess.run([str(x) for x in command], check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs)


def module_info(path, key):
    return run(['modinfo', '-F', key, path]).stdout.strip()


def validate_module(path, release):
    vermagic = module_info(path, 'vermagic')
    require(vermagic and vermagic.split()[0] == release,
            f'{path} is for another kernel; use --build with the matching prepared tree')
    if Path('/sys/module/page_migrate').exists():
        require(read('/sys/module/page_migrate/srcversion') == module_info(path, 'srcversion'),
                'loaded page_migrate differs from the module file; no automatic unload')


def validate_manager(path):
    require(os.access(path, os.X_OK), f'missing executable {path}; use --build')
    data = path.read_bytes()
    for marker in (b'M5 mode=MMIO', b'/run/lock/m5_manager.lock',
                   b'workers joined, request mapping released'):
        require(marker in data, f'{path} does not contain the revised MMIO/drain guards; use --build')
    libraries = run(['ldd', path]).stdout
    require('not found' not in libraries, f'manager libraries missing:\n{libraries}')


def check_idle():
    static_m5_mmio.idle_processes()
    for pattern in ('/sys/kernel/mm/damon/admin/kdamonds/*/state',
                    '/sys/kernel/debug/damon/monitor_on*',
                    '/sys/kernel/debug/damon/*/monitor_on*',
                    '/sys/module/damon_*/parameters/enable*'):
        for name in glob.glob(pattern):
            if Path(name).is_file():
                require(read(name) not in ('on', 'Y', 'y', '1'), f'DAMON is enabled: {name}')
    if Path('/sys/module/page_migrate/refcnt').exists():
        require(read('/sys/module/page_migrate/refcnt') == '0',
                'page_migrate still has a mapped/open user; stop and drain normally')


def check_topology():
    require(os.sysconf('SC_PAGE_SIZE') == 4096, 'requires 4 KB base pages')
    nodes = Path('/sys/devices/system/node')
    online = read(nodes/'online')
    require(online in ('0-1', '0-2'), f'unexpected SPR4 online NUMA nodes: {online}')
    cxl = 2 if online == '0-2' else 1
    for node in range(cxl):
        require(read(nodes/f'node{node}/cpulist'), f'expected DRAM node {node} with CPUs')
    require(not read(nodes/f'node{cxl}/cpulist'), f'expected CPU-less CXL node {cxl}')
    starts = []
    for block in re.split(r'(?=^Node )', Path('/proc/zoneinfo').read_text(), flags=re.M):
        if block.startswith(f'Node {cxl},'):
            starts.extend(int(x) << 12 for x in re.findall(r'\bstart_pfn:\s+(\d+)', block) if int(x))
    require(starts and min(starts) == static_m5_mmio.ADDRESS_REGISTERS[10],
            f'CXL node {cxl} physical base differs from the audited SPR4 map; do not initialize these FPGA addresses')
    device = static_m5_mmio.DEVICE
    require(read(device/'vendor') == '0x8086' and read(device/'device') == '0x0ddb', 'unexpected FPGA PCI identity')
    with (device/'config').open('rb', buffering=0) as stream:
        config = stream.read(6)
    require(len(config) == 6 and struct.unpack_from('<H', config, 4)[0] & 2,
            'FPGA BAR memory decode is disabled; complete platform/CXL enumeration first')
    return cxl


def mtrr_plan():
    require(Path('/proc/mtrr').exists(), 'MTRR interface is unavailable')
    data = Path('/proc/hint_buf').read_bytes()
    require(len(data) == 8, '/proc/hint_buf must contain one 64-bit physical address')
    base = struct.unpack('<Q', data)[0]
    require(base != 0 and base % 8192 == 0, 'hint-buffer address is not a nonzero 8 KB-aligned MTRR range')
    entries = Path('/proc/mtrr').read_text()
    for address, kb, kind in re.findall(r'base=0x([0-9a-fA-F]+).*?size=\s*(\d+)KB.*?(?:type=\s*|:\s*)([\w-]+)', entries):
        if int(address, 16) == base and int(kb) == 8 and kind == 'uncachable':
            return None
    return f'base=0x{base:x} size=0x2000 type=uncachable'


def arguments():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''Inspect from the artifact root with
  sudo python3 scripts/setup/cmdc/setup_m5_dsa.py --dry-run

Use --apply to configure the host with tracking and prefetch disabled.
Only confirm a shared CSR and HAPB reset if tracking has stayed off since.
See scripts/setup/README.md for initialization and readiness checks.''')
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--plan', action='store_true', help='print an offline plan without root, host inspection or changes')
    cli.add_argument('--shared-reset-confirmed', action='store_true', help='CSR and HAPB shared the last reset, with no tracker run since')
    cli.add_argument('--build', action='store_true', help='with --apply, build page_migrate, the revised MMIO manager and correctness tools; helper must be unloaded')
    cli.add_argument('--platform-tuning', action='store_true', help='opt in to legacy frequency/turbo/uncore, MTRR, demotion, swap and service settings')
    cli.add_argument('--batch-size', type=int, default=64, help='CPU mode 0 accepts 1 or 512, mode 16 requires 512; other modes use 32..512 in steps of 32 (default 64)')
    cli.add_argument('--mode', type=int, choices=(0, 4, 16, 66, 82), default=4,
                     help='CPU (0, split unmap 16), DSA baseline (4), or Type2 (66, 82)')
    cli.add_argument('--device', default='dsa0')
    cli.add_argument('--wq-size', type=int, default=128)
    cli.add_argument('--kernel-tree', type=Path, help='tree with tools/dsa/setup-migration.sh; default bundled helper tree')
    cli.add_argument('--module-build-tree', type=Path, help='prepared tree for helper build; default /lib/modules/$(uname -r)/build')
    cli.add_argument('--jobs', type=int, default=os.cpu_count() or 1)
    cli.add_argument('--cpupower', help='optional cpupower executable for additional frequency reporting')
    cli.add_argument('--log-dir', type=Path, help='new directory for --apply logs; default unique folder in results/setup')
    args = cli.parse_args()
    if not args.plan and os.geteuid():
        cli.error('run with sudo; FPGA BAR/proc interfaces are root-readable')
    if args.mode == 16:
        require(args.batch_size == 512, 'CPU split-unmap experiment requires outer batch 512')
    elif args.mode == 0:
        require(args.batch_size in (1, 512), 'CPU experiment requires outer batch 1 or 512')
    else:
        require(32 <= args.batch_size <= 512 and args.batch_size % 32 == 0, 'batch size must be 32..512 in steps of 32')
    require(re.fullmatch(r'dsa\d+', args.device), 'invalid DSA device')
    require(args.wq_size >= 16 and args.jobs > 0, 'queue needs at least 16 entries; jobs must be positive')
    return args


class Preparation:
    def __init__(self, args):
        self.args = args
        self.release = os.uname().release
        self.module = BUILD/'page_migrate.ko'
        self.manager = BUILD/'m5_manager'
        self.prepared = args.module_build_tree or Path('/lib/modules')/self.release/'build'
        self.kernel_tree = args.kernel_tree or REPO
        self.queue_args = ['bash', SETUP/'setup_dsa.sh', '--kernel-tree', self.kernel_tree,
                           '--device', args.device, '--chunk-pages', str(CHUNK),
                           '--wq-size', str(args.wq_size), '--batch-size', str(args.batch_size),
                           '--mode', str(args.mode)]
        if args.mode in (66, 82):
            self.queue_args = ['python3', SETUP/'setup_type2.py', '--batch-size', str(args.batch_size), '--mode', str(args.mode)]
        elif backend_name(args.mode) == 'cpu':
            self.queue_args = ['python3', SETUP/'setup_cpu.py', '--batch-size', str(args.batch_size), '--mode', str(args.mode)]
        self.logs = None
        self.step_number = 0

    def step(self, name, command, **kwargs):
        print('+ '+shlex.join([str(x) for x in command]), flush=True)
        result = run(command, check=False, **kwargs)
        if self.logs:
            self.step_number += 1
            (self.logs/f'{self.step_number:02d}-{name}.log').write_text(result.stdout)
        print(result.stdout, end='' if result.stdout.endswith('\n') else '\n', flush=True)
        require(result.returncode == 0, f'{name} failed (status {result.returncode}); inspect setup logs')
        return result.stdout

    def preflight(self):
        for executable in ('bash', 'modinfo', 'modprobe', 'insmod', 'ldd'):
            require(shutil.which(executable), f'missing command: {executable}')
        check_idle()
        self.cxl_node = check_topology()
        require(os.access(PCM, os.X_OK), f'missing PCM daemon expected by manager: {PCM}')
        if self.args.build:
            require(not Path('/sys/module/page_migrate').exists(),
                    '--build requires unloaded page_migrate; after a warm setup omit --build. No automatic unload.')
            for executable in ('make', 'cmake', 'c++', 'cc'):
                require(shutil.which(executable), f'missing build command: {executable}')
            require(read(self.prepared/'include/config/kernel.release') == self.release,
                    'helper build tree does not match uname -r')
            for relative in ('Module.symvers', 'include/generated/autoconf.h'):
                require((self.prepared/relative).is_file(), f'missing prepared build artifact: {relative}')
        else:
            validate_module(self.module, self.release)
            validate_manager(self.manager)
        if not Path('/dev/cpu/0/msr').exists():
            module_info('msr', 'filename')
        if self.args.platform_tuning:
            for executable in ('wrmsr', 'rdmsr', 'swapon', 'systemctl'):
                require(shutil.which(executable), f'missing tuning command: {executable}')
            self.mtrr = None if self.args.mode in (0, 16, 66, 82) else mtrr_plan()
        for policy in cpu_frequency.online_policies():
            cpu_frequency.supported(policy)
        hardware = json.loads(self.step('fpga-inspect', ['bash', SETUP/'setup_static_m5.sh', '--dry-run', '--initialize-addresses']))
        if self.args.apply and hardware['reset_confirmation_required']:
            require(self.args.shared_reset_confirmed, 'FPGA needs initialization; establish shared reset history and pass --shared-reset-confirmed')
        self.step('copy-preflight', self.queue_args + ['--dry-run'])
        return hardware

    def write_control(self, path, value):
        path = Path(path)
        expected = {str(value)}
        if path.name == 'demotion_enabled':
            expected.add('true' if int(value) else 'false')
        if read(path) not in expected:
            print(f'+ write {value} to {path}', flush=True)
            path.write_text(str(value)+'\n')
        require(read(path) in expected, f'readback failed: {path}')

    def build(self):
        # Never overwrite the canonical module until a successful matching build.
        with tempfile.TemporaryDirectory(prefix='page-migrate-build-', dir=self.logs) as tmp:
            stage = Path(tmp)
            for name in ('page_migrate.c', 'Makefile'):
                shutil.copy2(REPO/'kmods/kmod_batch_mig'/name, stage/name)
            self.step('build-helper', ['make', '-C', stage, f'KDIR={self.prepared}', f'-j{self.args.jobs}'])
            validate_module(stage/'page_migrate.ko', self.release)
            BUILD.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage/'page_migrate.ko', self.module)
        self.step('configure-manager', ['cmake', '-S', REPO/'m5_manager_userspace', '-B', self.manager.parent])
        self.step('build-manager', ['cmake', '--build', self.manager.parent, '--parallel', str(self.args.jobs)])
        self.step('build-checkers', ['make', '-C', REPO/'m5_migration_check', f'OUT={BUILD}', f'-j{self.args.jobs}'])
        validate_manager(self.manager)

    def tune(self):
        self.write_control('/sys/kernel/mm/numa/demotion_enabled', 1)
        self.step('enable-swap', ['swapon', '-a'])
        no_turbo = Path('/sys/devices/system/cpu/intel_pstate/no_turbo')
        if no_turbo.exists():
            self.write_control(no_turbo, 1)
        else:
            # Set bit 38 and preserve all other IA32_MISC_ENABLE bits.
            for cpu in sorted(Path('/sys/devices/system/cpu').glob('cpu[0-9]*')):
                online = cpu/'online'
                if online.exists() and read(online) != '1':
                    continue
                index = cpu.name[3:]
                current = int(run(['rdmsr', '-p', index, '0x1a0']).stdout.strip(), 16)
                self.step(f'turbo-cpu{index}', ['wrmsr', '-p', index, '0x1a0', hex(current | (1 << 38))])
        self.step('uncore-frequency', ['wrmsr', '-a', '0x620', '0x1919'])
        # CPU migration has no copy doorbell and must not initialize/read it.
        if backend_name(self.args.mode) != 'cpu':
            self.mtrr = mtrr_plan()
            if self.mtrr is not None:
                with Path('/proc/mtrr').open('w') as stream:
                    stream.write(self.mtrr+'\n')
            (self.logs/'mtrr-after.txt').write_text(Path('/proc/mtrr').read_text())
        for unit in ('rshim.service', 'kubelet.service'):
            state = run(['systemctl', 'show', '--property=LoadState', '--value', unit], check=False)
            if state.returncode == 0 and state.stdout.strip() not in ('not-found', ''):
                self.step('stop-'+unit, ['systemctl', 'stop', unit])

    def readiness(self):
        check_idle()
        result = run(['python3', REPO/'testing_scripts/test_page_mig/check_static_m5.py',
                      '--require-idle', '--mode', str(self.args.mode),
                      '--batch-size', str(self.args.batch_size), '--device', self.args.device], check=False)
        state = json.loads(result.stdout)
        settings = {'outer_batch': read('/proc/offload_migrate_batch_size'),
                    'numa_balancing': read('/proc/sys/kernel/numa_balancing'),
                    'msr_device': Path('/dev/cpu/0/msr').exists()}
        bounds = {p.name: cpu_frequency.limits(p) for p in cpu_frequency.online_policies()}
        settings['cpu_frequency_limits_khz'] = bounds
        settings['cpu_frequency_target_khz'] = cpu_frequency.TARGET_KHZ
        locked = all(v == (cpu_frequency.TARGET_KHZ,) * 2 for v in bounds.values())
        ready = locked and state['valid'] and settings['outer_batch'] == str(self.args.batch_size) and settings['numa_balancing'] == '0' and settings['msr_device']
        return {'ready': bool(ready), 'helper_and_fpga': state, 'settings': settings}

    def apply(self, experiment_fd, manager_fd=None):
        if self.args.build:
            self.build()
        check_idle()
        hardware = ['bash', SETUP/'setup_static_m5.sh', '--apply', '--initialize-addresses', '--lock-fd', str(experiment_fd)]
        if self.args.shared_reset_confirmed:
            hardware.append('--shared-reset-confirmed')
        self.step('fpga-prepare', hardware, pass_fds=(experiment_fd,))
        if not Path('/sys/module/page_migrate').exists():
            self.step('load-helper', ['insmod', self.module])
        validate_module(self.module, self.release)
        if not Path('/dev/cpu/0/msr').exists():
            self.step('load-msr', ['modprobe', 'msr'])
        if self.args.mode in (66, 82):
            # Select it before the mode write allocates the pair and hint buffers.
            selector = Path('/proc/cxl_buffer_node')
            if selector.exists():
                self.write_control(selector, self.cxl_node)
            else:
                require(self.cxl_node == 2, 'this kernel fixes CXL buffers on node 2')
            (self.logs/'cxl_buffer_node.txt').write_text(str(self.cxl_node)+'\n')
        if 'CMD_AE_TYPE2_MASK' in os.environ:
            mask = os.environ['CMD_AE_TYPE2_MASK']
            require(mask in ('0', '3'), 'invalid Type2 options')
            expected = mask if self.args.mode == 82 else '0'
            if Path('/proc/type2_migrate_opts').exists():
                self.write_control('/proc/type2_migrate_opts', expected)
            else:
                require(expected == '0', 'Type2 A+B requires the selectable A+B kernel')
            (self.logs/'type2_mask.txt').write_text(expected+'\n')
        self.write_control('/proc/cxl_migrate_node', 0)
        self.write_control('/proc/cxl_migrate_batch', HELPER_CAP)
        self.write_control('/proc/sys/kernel/numa_balancing', 0)
        if backend_name(self.args.mode) == 'cpu':
            command = self.queue_args + ['--apply', '--lock-fd', str(experiment_fd)]
            inherited = (experiment_fd,)
            if manager_fd is not None:
                command += ['--manager-lock-fd', str(manager_fd)]
                inherited += (manager_fd,)
            self.step('copy-apply', command, pass_fds=inherited)
        else:
            self.step('copy-apply', self.queue_args + ['--apply'])
        if self.args.platform_tuning:
            self.tune()
        self.step('cpu-frequency', ['python3', SETUP/'cpu_frequency.py', '--apply'])
        if self.args.cpupower:
            self.step('cpu-frequency-info', [self.args.cpupower, '--cpu', 'all', 'frequency-info'])
        final = self.readiness()
        (self.logs/'readiness.json').write_text(json.dumps(final, indent=2)+'\n')
        require(final['ready'], 'final readiness failed; inspect readiness.json; setup did not start tracking')
        return final


def main():
    args = arguments()
    if getattr(args, 'plan', False):
        print(json.dumps({'offline_plan': True, 'copy_backend': backend_name(args.mode),
                          'copy_mode': args.mode, 'outer_batch': args.batch_size,
                          'helper_cap': HELPER_CAP, 'target_node': 0, 'numa_balancing': 0,
                          'build_on_apply': args.build, 'platform_tuning': args.platform_tuning,
                          'requires': ['matching helper and guarded MMIO manager',
                                       'idle FPGA tracker with HAPB and prefetch disabled',
                                       'unused shared reset confirmation before FPGA address changes'],
                          'dsa_required': args.mode in (4, 84),
                          'type2_copy_setup_required': args.mode in (66, 82),
                          'cpu_frequency_target_khz': cpu_frequency.TARGET_KHZ, 'starts_workload': False}, indent=2))
        return 0
    setup = Preparation(args)
    status = {'mode': 'apply' if args.apply else 'dry-run', 'kernel': setup.release,
              'copy_mode': args.mode, 'copy_backend': backend_name(args.mode),
              'boot_id': read('/proc/sys/kernel/random/boot_id'), 'batch_size': args.batch_size,
              'chunk_pages': None if backend_name(args.mode) == 'cpu' else CHUNK, 'helper_cap': HELPER_CAP, 'target_node': 0,
              'platform_tuning': args.platform_tuning, 'build': args.build, 'success': False}
    with ExitStack() as locks:
        if args.apply:
            for path in (static_m5_mmio.LOCK_PATH, Path('/run/lock/m5_manager.lock')):
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
                lock = locks.enter_context(os.fdopen(fd, 'a'))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if path == static_m5_mmio.LOCK_PATH:
                    experiment_fd = lock.fileno()
                else:
                    manager_fd = lock.fileno()
        hardware = setup.preflight()
        status['preflight_passed'] = True
        status['hardware_before'] = hardware
        if not args.apply:
            print(f'\nPlan: kernel={setup.release}; helper tree={setup.prepared}; copy backend={backend_name(args.mode)}')
            print(f'  helper=node0/cap{HELPER_CAP}; NUMA balancing=0; mode{args.mode}; outer{args.batch_size}')
            if args.mode in (66, 82):
                print('  Type2: kernel-owned pair buffer, uncachable hint MTRR, CSR65 hint snoop, completion groups of 32')
            elif backend_name(args.mode) != 'cpu':
                print(f'  DSA helper tree={setup.kernel_tree}; module chunk32; queue{args.wq_size}')
            else:
                print('  CPU: synchronous copy; no copy-engine or hint-MTRR setup')
            if args.mode == 4:
                print('  Baseline: one eligible copy group, mapping after TLB flush, complete/cleanup before remap; WQ max_batch_size >= 512')
            print('  FPGA CSR24/HAPB disabled; initialize CSR10/13/14 only from an unused shared reset')
            print('  '+('Build matching helper, MMIO manager and checkers' if args.build else 'Reuse matching helper/manager; load helper if absent'))
            print('  Platform tuning '+('requested (applied only with --apply)' if args.platform_tuning else 'not requested'))
            status['readiness'] = setup.readiness()
            status['success'] = True
            print(json.dumps(status, indent=2))
            print('Dry run complete: no builds, modules, registers, queues or settings changed.')
            return 0
        if args.log_dir:
            args.log_dir.mkdir(parents=True, exist_ok=False)
            setup.logs = args.log_dir
        else:
            root = (Path(os.environ.get('CMD_AE_RESULTS', AE/'results'))/'setup') / {'cpu': 'ucr_m5_setup', 'cxl': 'type2_m5_setup', 'dsa': 'dsa_m5_setup'}[backend_name(args.mode)]
            root.mkdir(parents=True, exist_ok=True)
            setup.logs = Path(tempfile.mkdtemp(prefix=datetime.now().strftime('%Y%m%dT%H%M%S')+'-', dir=root))
            setup.logs.chmod(0o755)
        print(f'Setup logs: {setup.logs}', flush=True)
        try:
            status['readiness'] = setup.apply(experiment_fd, manager_fd)
            status['success'] = True
            status['binary_sha256'] = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (setup.module, setup.manager, PCM)}
        except BaseException as error:
            status['error'] = str(error)
            raise
        finally:
            status['finished_utc'] = datetime.now(timezone.utc).isoformat()
            (setup.logs/'status.json').write_text(json.dumps(status, indent=2)+'\n')
        print(f'Ready for static_m5 + {backend_name(args.mode)}. Tracking is disabled; start tests separately.')
        return 0


if __name__ == '__main__':
    def interrupted(signum, _frame):
        raise RuntimeError(f'interrupted by {signal.Signals(signum).name}; setup may be partial')

    signal.signal(signal.SIGTERM, interrupted)
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f'setup_m5_dsa: {error}')
