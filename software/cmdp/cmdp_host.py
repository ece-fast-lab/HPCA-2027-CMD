"""Check the CMD-P host and manage FPGA and CPU settings."""
from contextlib import contextmanager
from pathlib import Path
import ctypes
import datetime
import fcntl
import hashlib
import json
import mmap
import os
import re
import signal
import struct
import subprocess
import time

DEVICE = Path('/sys/bus/pci/devices/0000:43:00.1')
CXL_BUFFER_NODE = Path('/proc/cxl_buffer_node')
MEMORY_SYSFS = Path('/sys/devices/system/memory')
NODE_SYSFS = Path('/sys/devices/system/node')
BUFFER_BYTES = 1 << 33
MEMORY_NODE = 1
HINT_BYTES = 8192
HWPF_MASK = 0x2f
REGS = (0, 8, 9, 10, 13, 14, 15, 16, 17, 18, 54, 60, 61, 62, 63, 64, 66, 68, 95)


class SetupError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise SetupError(message)


def stamp():
    from zoneinfo import ZoneInfo
    return datetime.datetime.now(ZoneInfo('America/Chicago')).isoformat(timespec='milliseconds')


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


class Evidence:
    def __init__(self, directory):
        self.path = Path(directory)
        self.path.mkdir(parents=True, exist_ok=False)
        self.actions = []

    def save(self, name, value):
        (self.path / name).write_text(json.dumps(value, indent=2) + '\n')

    def action(self, **record):
        self.actions.append({'chicago': stamp(), **record})
        self.save('actions.json', self.actions)


def command(args):
    result = subprocess.run(args, text=True, capture_output=True, env={**os.environ, 'LC_ALL': 'C'})
    require(result.returncode == 0, f'{args[0]} failed: {result.stderr.strip() or result.stdout.strip()}')
    return result.stdout


def check_host():
    require(os.geteuid() == 0, 'Run with sudo on SPR4.')
    require(os.uname().nodename == 'janux-spr4', 'This procedure is only for janux-spr4.')
    for function in ('0', '1'):
        dev = DEVICE.with_name('0000:43:00.' + function)
        require(dev.exists(), f'Missing FPGA PCI function {dev.name}; load hppb_2chan first.')
        require((dev / 'vendor').read_text().strip() == '0x8086' and
                (dev / 'device').read_text().strip() == '0x0ddb', 'Unexpected FPGA PCI device.')
    require(Path('/proc/hint_buf').exists(), 'Missing /proc/hint_buf; boot the SPR4 migration kernel.')


@contextmanager
def machine_lock():
    with open('/run/lock/spr4-type2.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SetupError('Another Type2 setup/verification script holds the machine lock.') from exc
        yield


def require_no_users():
    users = []
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            name = (proc / 'comm').read_text().strip()
            maps = (proc / 'maps').read_text()
            if name in {'fpga_test', 'type2_preflight', 'm5_manager'} or '/proc/cmdp_local' in maps or '/proc/buff_test' in maps or '/proc/hint_buf' in maps:
                users.append(f'{proc.name}:{name}')
        except (FileNotFoundError, ProcessLookupError):
            continue
    require(not users, 'Stop active FPGA/buffer users before proceeding: ' + ', '.join(users))


def online_cpus():
    cpus = []
    for part in Path('/sys/devices/system/cpu/online').read_text().strip().split(','):
        first, _, last = part.partition('-')
        cpus.extend(range(int(first), int(last or first) + 1))
    require(bool(cpus), 'No online CPUs found.')
    return cpus


def msr(cpu, reg, value=None):
    fd = os.open(f'/dev/cpu/{cpu}/msr', os.O_RDONLY if value is None else os.O_RDWR)
    try:
        if value is not None:
            require(os.pwrite(fd, value.to_bytes(8, 'little'), reg) == 8, 'Short MSR write.')
        data = os.pread(fd, 8, reg)
        require(len(data) == 8, 'Short MSR read.')
        return int.from_bytes(data, 'little')
    finally:
        os.close(fd)


def pci_command(value=None):
    fd = os.open(DEVICE / 'config', os.O_RDONLY if value is None else os.O_RDWR)
    try:
        if value is not None:
            require(os.pwrite(fd, struct.pack('<H', value), 4) == 2, 'Short PCI command write.')
        data = os.pread(fd, 2, 4)
        require(len(data) == 2, 'Short PCI command read.')
        return struct.unpack('<H', data)[0]
    finally:
        os.close(fd)


@contextmanager
def bar_mapping(writable=False):
    require(pci_command() & 2, 'FPGA BAR memory decoding is off; run setup first.')
    fd = os.open(DEVICE / 'resource2', (os.O_RDWR if writable else os.O_RDONLY) | os.O_SYNC)
    try:
        with mmap.mmap(fd, 4096, flags=mmap.MAP_SHARED,
                       prot=mmap.PROT_READ | (mmap.PROT_WRITE if writable else 0)) as bar:
            yield bar
    finally:
        os.close(fd)


def reg_read(bar, reg):
    return struct.unpack_from('<Q', bar, reg * 8)[0]


def reg_write(bar, reg, value):
    cell = ctypes.c_uint64.from_buffer(bar, reg * 8)
    try:
        cell.value = value
        require(cell.value == value, f'CSR {reg} readback mismatch.')
    finally:
        del cell


def wait_quiet(bar, timeout=2):
    deadline = time.monotonic() + timeout
    previous = reg_read(bar, 63)
    while time.monotonic() < deadline:
        time.sleep(.1)
        current = reg_read(bar, 63)
        if current == previous:
            return current
        previous = current
    raise SetupError('CSR 63 is still changing with push disabled; inspect FPGA traffic before continuing.')


def proc_pa(name):
    with open('/proc/' + name, 'rb', buffering=0) as stream:
        data = stream.read(8)
    require(len(data) == 8, f'/proc/{name} did not return an eight-byte PA.')
    return int.from_bytes(data, 'little')


def buffer_parameters():
    root = Path('/sys/module/buff_test/parameters')
    if not root.exists():
        return None
    return {name: int((root / name).read_text()) for name in ('memory_node', 'buffer_size')}


def selected_buffer_node():
    return int(CXL_BUFFER_NODE.read_text()) if CXL_BUFFER_NODE.exists() else None


def validate_buffer(parameters, node=None):
    node = MEMORY_NODE if node is None else node
    require(parameters == {'memory_node': node, 'buffer_size': BUFFER_BYTES},
            f'buff_test must use memory_node={node} buffer_size={BUFFER_BYTES}; found {parameters}. '
            'The script will not unload an existing buffer. Stop its users and replace it explicitly.')


def physical_buffer_placement(source, hint, node, size=BUFFER_BYTES):
    block_bytes = int((MEMORY_SYSFS / 'block_size_bytes').read_text(), 16)
    def blocks(base, size):
        return list(range(base // block_bytes, (base + size - 1) // block_bytes + 1))

    arena = blocks(source, size)
    door = blocks(hint, HINT_BYTES) if hint is not None else []
    missing = []
    for block in sorted(set(arena + door)):
        state = NODE_SYSFS / f'node{node}' / f'memory{block}' / 'state'
        if not state.exists() or state.read_text().strip() != 'online':
            missing.append(block)
    require(not missing, f'Physical memory blocks {missing} are outside online node {node} for the arena or hint pages')
    return dict(node=node, block_bytes=block_bytes, arena_blocks=arena, hint_blocks=door)


def validate_addresses(source, hint):
    require(source > 0 and source % 4096 == 0 and source + BUFFER_BYTES <= (1 << 50),
            'Invalid or unencodable source PA/range.')
    require(hint > 0 and hint % HINT_BYTES == 0 and hint + HINT_BYTES <= (1 << 50),
            'Hint allocation must be nonzero and 8 KiB aligned.')
    require(source + BUFFER_BYTES <= hint or hint + HINT_BYTES <= source,
            'CXL and hint allocations overlap.')


def parse_mtrr(text):
    entries = []
    for line in text.splitlines():
        match = re.fullmatch(r'reg(\d+): base=(0x[0-9a-fA-F]+).*?size=\s*(\d+)([KMG])B,.*?:\s*([\w-]+)', line.strip())
        require(match is not None, 'Unrecognized /proc/mtrr entry: ' + line)
        entries.append({'reg': int(match[1]), 'base': int(match[2], 16),
                        'size': int(match[3]) << {'K': 10, 'M': 20, 'G': 30}[match[4]], 'type': match[5]})
    return entries


def overlaps(base, size, entry):
    return base < entry['base'] + entry['size'] and entry['base'] < base + size


def hint_mtrr_present(entries, source, hint):
    validate_addresses(source, hint)
    for entry in entries:
        if overlaps(source, BUFFER_BYTES, entry):
            require(entry['type'] == 'write-back', 'A non-WB MTRR overlaps the CXL arena; review memory types.')
        if overlaps(hint, HINT_BYTES, entry) and entry['type'] != 'write-back':
            require(entry['type'] == 'uncachable' and entry['base'] == hint and entry['size'] == HINT_BYTES,
                    'A conflicting MTRR overlaps the hint pages; review it without deleting unrelated entries.')
    require(any(e['type'] == 'write-back' and e['base'] <= source and
                e['base'] + e['size'] >= source + BUFFER_BYTES for e in entries),
            'Expected a WB MTRR covering the CXL arena.')
    return any(e['base'] == hint and e['size'] == HINT_BYTES and e['type'] == 'uncachable' for e in entries)


def expected_csrs(source, hint):
    return {8: 0x800001ff, 9: 0x800001ff, 10: source, 14: 0x7c80000000,
            15: 0, 16: BUFFER_BYTES, 17: 0x400, 18: 0, 60: 0, 61: 0, 64: hint + 4096}


def core_clock_state():
    base = Path('/sys/devices/system/cpu/cpufreq')
    fields = ('affected_cpus', 'scaling_governor', 'scaling_min_freq', 'scaling_max_freq', 'scaling_setspeed')
    policies = {p.name: {name: (p / name).read_text().strip() for name in fields}
                for p in sorted(base.glob('policy*'))}
    return dict(online_cpus=online_cpus(), policies=policies, boost=(base / 'boost').read_text().strip())


def cores_locked_at_2ghz(state):
    policies = state['policies']
    covered = {int(cpu) for name, p in policies.items()
               for cpu in p.get('affected_cpus', name.removeprefix('policy')).split()}
    return bool(policies) and covered == set(state['online_cpus']) and all(
        p['scaling_governor'] == 'userspace' and
        p['scaling_min_freq'] == p['scaling_max_freq'] == p['scaling_setspeed'] == '2000000'
        for p in policies.values())


def require_core_clock():
    state = core_clock_state()
    require(cores_locked_at_2ghz(state) and state['boost'] == '0',
            'SPR4 requires a 2 GHz lock on every online CPU with turbo disabled. Run scripts/setup/cmdp-system.sh --apply.')
    return state


def snapshot(bar):
    first = reg_read(bar, 0)
    time.sleep(.01)
    second = reg_read(bar, 0)
    state = {'chicago': stamp(), 'host': os.uname().nodename, 'kernel': os.uname().release,
             'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
             **core_clock_state(),
             'msr': {str(cpu): {hex(reg): msr(cpu, reg) for reg in (0x1a4, 0x620, 0xc8b)} for cpu in online_cpus()},
             'buffer_parameters': buffer_parameters(),
             'source_pa': proc_pa('buff_test') if Path('/proc/buff_test').exists() else None,
             'hint_pa': proc_pa('hint_buf'), 'mtrr': Path('/proc/mtrr').read_text(),
             'pci_command': pci_command(), 'csr': {str(reg): reg_read(bar, reg) for reg in REGS},
             'clock_advances': first != second,
             'pci_function0': command(['lspci', '-s', '43:00.0', '-vv'])}
    return state


def configuration_checks(state):
    validate_buffer(state['buffer_parameters'])
    source, hint = state['source_pa'], state['hint_pa']
    uc = hint_mtrr_present(parse_mtrr(state['mtrr']), source, hint)
    checks = {
        'cpu_2ghz': cores_locked_at_2ghz(state),
        'boost_off': state['boost'] == '0',
        'hwpf_off': all(p['0x1a4'] & HWPF_MASK == HWPF_MASK for p in state['msr'].values()),
        'uncore': all(p['0x620'] == 0x817 for p in state['msr'].values()),
        'type2_msr': all(p['0xc8b'] & 0x7ff == 0x7ff for p in state['msr'].values()),
        'hint_uc_mtrr': uc, 'pci_memory_decode': bool(state['pci_command'] & 2),
        'cxl_enabled': bool(re.search(r'CXLCtl:\s+Cache\+ IO\+ Mem\+', state['pci_function0'])),
        'fpga_clock': state['clock_advances'],
    }
    checks.update({f'csr_{reg}': state['csr'][str(reg)] == value for reg, value in expected_csrs(source, hint).items()})
    return checks


def require_checks(checks):
    require(all(checks.values()), 'Configuration checks failed: ' + ', '.join(k for k, v in checks.items() if not v))


def stop_child(child):
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        child.wait()
        return
    try:
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        # A child may outlive its process-group leader or ignore SIGTERM.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait(timeout=5)


def interrupt(signum, frame):
    raise KeyboardInterrupt(f'Interrupted by signal {signum}')
