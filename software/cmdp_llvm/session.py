"""SPR4 host setup and restoration for the FID1 LLVM application worker."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import time

from cmdp_host import require as check


def save(path, obj):
    path.write_text(json.dumps(obj, indent=2) + '\n')


@contextmanager
def restore_cpu(hw, root):
    # AE configures clocks and MSRs globally. Save their boot values here
    # so the milestone check does not leave a benchmark frequency policy.
    freq = Path('/sys/devices/system/cpu/cpufreq')
    boost = freq / 'boost'
    fields = ['scaling_governor', 'scaling_min_freq', 'scaling_max_freq']
    state = {p.name: {k: (p/k).read_text().strip() for k in fields}
             for p in freq.glob('policy*')}
    for name, values in state.items():
        if values['scaling_governor'] == 'userspace':
            values['scaling_setspeed'] = (freq/name/'scaling_setspeed').read_text().strip()
    old = boost.read_text().strip()
    registers = {i: {r: hw.msr(i, r) for r in (0x1a4, 0x620, 0xc8b)}
                 for i in hw.online_cpus()}
    save(root/'cpu-before.json', dict(boost=old, frequency=state, msr=registers))
    # On SPR4 write only the low mask. Never write back the high bits.
    # Do not try this on other platforms or unfamiliar configurations.
    configured = []
    try:
        for cpu in registers:
            value = hw.msr(cpu, 0xc8b)
            if value & 0x7ff == 0x7ff:
                continue
            check(value == 0x6000, f'unexpected SPR4 mask {value:#x}')
            actual = hw.msr(cpu, 0xc8b, 0x7ff)
            configured.append(dict(cpu=cpu, before=value, write=0x7ff, after=actual))
            save(root/'type2-mask.json', configured)
            check(actual == 0x67ff, 'unexpected SPR4 mask readback')
        yield
    finally:
        errors = []
        for cpu, values in registers.items():
            for reg, v in values.items():
                try:
                    if hw.msr(cpu, reg) != v:
                        # Restore the original full mask. SPR4 rejects a zero write.
                        check(hw.msr(cpu, reg, v) == v, 'MSR readback')
                except Exception as e:
                    errors.append([cpu, reg, str(e)])
        if boost.read_text().strip() != old:
            boost.write_text(old)
        for name, values in state.items():
            for key in ['scaling_min_freq', 'scaling_max_freq', 'scaling_governor', 'scaling_setspeed']:
                if key not in values:
                    continue
                p = freq / name / key
                try:
                    if p.read_text().strip() != values[key]:
                        p.write_text(values[key])
                    deadline = time.monotonic() + 3
                    while p.read_text().strip() != values[key] and time.monotonic() < deadline:
                        time.sleep(.01)
                    check(p.read_text().strip() == values[key], 'clock readback')
                except Exception as e:
                    errors.append([name, key, str(e)])
        check(boost.read_text().strip() == old, 'boost readback')
        save(root/'cpu-restore.json', dict(errors=errors))
        check(not errors, f'CPU restoration issues in {root}')


@contextmanager
def device_session(root, setup, hw, scaling):
    """Run a verified build with exclusive FID1 access and restore CPU settings."""
    def terminate(*_):
        raise InterruptedError('hardware comparison interrupted')
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGHUP, terminate)
    with setup.exclusive(cxl_only=True):
        with hw.bar_mapping(writable=False) as bar:
            setup.check_idle(bar)
            check(hw.reg_read(bar, 105) == scaling.SIGNATURE, 'expected idle FID1 in VA mode')
            hw.wait_quiet(bar)
        if any(not Path(f'/dev/cpu/{i}/msr').exists() for i in hw.online_cpus()):
            hw.command(['modprobe', 'msr'])
        with restore_cpu(hw, root), setup.prepare(root/'setup', True, restore=True,
                                                  cxl_only=True, fid1=True) as (bar, buffers):
            affinity = os.sched_getaffinity(0)
            os.sched_setaffinity(0, {31})
            try:
                yield bar, buffers
            finally:
                os.sched_setaffinity(0, affinity)
            setup.check_idle(bar)
            state = hw.snapshot(bar)
            hw.require_checks(hw.configuration_checks(state))
            save(root/'postflight.json', state)
