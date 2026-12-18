"""Read the archived bpftrace migration_entry_wait summary (microseconds)."""
import re


def blocking(folder):
    data = (folder / 'fault.log').read_text()
    if 'Tracing page fault latency for PID' not in data or 'Latency histograms (us):' not in data:
        raise ValueError(f'{folder}: incomplete migration_entry_wait trace')
    for heading in ('Counts by type:', 'Max latency observed (us):', 'Average minor fault (us):'):
        if heading not in data:
            raise ValueError(f'{folder}: truncated migration_entry_wait summary')
    patterns = (r'^@count\[minor\]: (\d+)$', r'^@avg_minor: (\d+)$', r'^@max_us\[minor\]: (\d+)$')
    groups = [set(re.findall(p, data, re.M)) for p in patterns]
    if re.search(r'^@ts\[', data, re.M):
        raise ValueError(f'{folder}: Redis had a migration wait in flight when tracing stopped')
    if all(values <= {'0'} for values in groups):
        return ['0', '', '']
    if any(len(values) != 1 for values in groups):
        raise ValueError(f'{folder}: inconsistent BPF summary {groups}')
    return [next(iter(values)) for values in groups]
