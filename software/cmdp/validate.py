"""Figure 12 matrix and offline validation of native samples and hardware evidence."""
import csv
import json
from pathlib import Path
from statistics import mean

import cmdp_host as hw
import scaling
from setup import CPU, IDLE, KERNEL, CURRENT_KERNEL
from cmdp_host import require, HWPF_MASK, cores_locked_at_2ghz

CONFIGS = {
    'local': (0, False, False),
    'local-hwpf': (0, True, False),
    'cxl': (1, False, False),
    'cxl-hwpf': (1, True, False),
    'cxl-cmdp': (1, False, True),
}
SIZES = {'12a': (16, 32, 64, 128, 256, 512), '12b': (1024,)}
FILES = {'12a': 'latency.csv', '12b': 'throughput.csv'}
BUILD_A = '61205290163b2a7fb617e913a5de53ece43b3e25'
BASELINE = '26bbcf283e214da817c82f087f6cfad4d29449d6'
MASK = (1 << 64) - 1


def matrix(exp, case=None, mib=None):
    for size in SIZES[exp]:
        for name, (node, hwpf, push) in CONFIGS.items():
            if (case and name != case) or (mib and mib != size):
                continue
            chase = exp == '12a'
            yield dict(experiment=exp, case=name, size_mib=size, node=node, cpu=CPU,
                       hwpf=int(hwpf), cmdp=int(push), sample_ms=500, samples=5, warmups=1,
                       stride_bytes=64 if chase else 8, lines=(4 if chase else 128) if push else 0,
                       ahead_bytes=(8192 if chase else 65536) if push else 0,
                       hints_per_packet=(2 if chase else 8) if push else 0)


def table(stream, rows, delimiter=','):
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter=delimiter, lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)


def label(row):
    return f"{row['case']}-{row['size_mib']}m"


def samples(row, events):
    require([e['type'] for e in events] == ['mapping'] + ['sample'] * 6 + ['check'],
            'Incomplete native output')
    mapping, check = events[0], events[-1]
    size = row['size_mib'] << 20
    push, chase = row['cmdp'], row['experiment'] == '12a'
    require(mapping['size'] == size and mapping['node'] == row['node'] and mapping['chase'] == chase
            and mapping['cmdp'] == push and check['cpu'] == CPU, 'Wrong worker, data mapping or workload')
    require(not push or mapping['csr66'] == mapping['va'] - mapping['pa'], 'VA to PA mismatch')
    values = []
    group = (1600 if push else 200) if chase else 8192
    for i, item in enumerate(events[1:-1]):
        elapsed = item['end_ns'] - item['begin_ns']
        count = item['operations']
        require(item['index'] == i and 450000000 <= elapsed <= 750000000 and
                (i == 0 or item['begin_ns'] == events[i]['end_ns']), 'Invalid sampling interval')
        require(count >= 0 and count % group == 0 and (i == 0 or count > 0), 'Invalid operation count')
        if i:
            values.append(dict(case=row['case'], size_mib=row['size_mib'], sample=i, elapsed_ns=elapsed,
                               operations=count, ns_per_chase=elapsed / count if chase else '',
                               mops_s=count * 1000 / elapsed if not chase else '',
                               cpu_gb_s=count * 8 / elapsed if not chase else ''))
    total = sum(e['operations'] for e in events[1:-1]) + check['tail']
    require(total == check['operations'] and check['tail'] >= 0 and check['tail'] % group == 0,
            'Warmup, timed samples and tail do not add up')
    packets = total // (8 if chase else 8192) if push else 0
    require(check['packets'] == packets, 'Unexpected sender packet count')
    if chase:
        expected = mapping['va'] + 64 * (total % (size // 64))
    else:
        length = size // 8
        passes, tail = divmod(total, length)
        expected = (passes * (length * (length + 1) // 2) + tail * (tail + 1) // 2) & MASK
    require(expected == check['actual'] == check['expected'], 'Final pointer or checksum mismatch')
    return values


def check_diag(value):
    require(value >> 20 == IDLE >> 20, 'Unexpected CSR 95 image or sticky fault')
    require(all(((value >> shift) & 1023) <= 480 for shift in (0, 10)), 'Read credit limit exceeded')


def counters(row, events, info, progress):
    start, stop = events[2]['begin_ns'], events[-2]['end_ns']
    a, b = info['before'], info['after']
    push = bool(row['cmdp'])
    def delta(i):
        return (b[str(i)] - a[str(i)]) & MASK

    for snap in (a, b):
        require(snap['95'] == IDLE and snap['60'] == snap['18'] == 0 and snap['68'] & 0x1ff07 == 5,
                'Outstanding reads, sticky faults or incomplete drain')
    for csr in (62, 74, 75, 87, 88):
        require(delta(csr) == 0, f'Abort, PA reject, invalid hint or engine drop at CSR {csr}')
    require(len(progress) >= 2, 'No hardware samples')
    require(progress[0]['time_ns'] <= start < stop <= progress[-1]['time_ns'], 'No sample coverage')
    require(all(0 < y['time_ns'] - x['time_ns'] < 600000000 for x, y in zip(progress, progress[1:])),
            'Counter sampling gap')
    for p in progress:
        check_diag(p['95'])
        require((p['msr'] & HWPF_MASK) == (0 if row['hwpf'] else HWPF_MASK), 'HWPF changed')
    window = [p for p in progress if start <= p['time_ns'] <= stop]
    require(len(window) >= 9, 'Insufficient timed hardware samples')
    require(all(bool(p['60'] & (1 << 31)) == push for p in window), 'Wrong CMD-P enable state')
    if push:
        require(all(p['66'] == events[0]['csr66'] for p in window), 'Translation offset changed')
        require(all(x['63'] != y['63'] for x, y in zip(window, window[1:])), 'CMD-P stopped progressing')
        require(delta(63) > 0 and delta(92) > 0 and delta(69) > 0, 'Missing push traffic')
    else:
        require(not any(delta(i) for i in (63, 69, 70, 76, 92)) and not any(p['60'] for p in progress),
                'Unexpected CMD-P activity in CPU control')
    hits, misses = delta(69), delta(70)
    writes = (window[-1]['63'] - window[0]['63']) & MASK
    out = dict(sender_packets=events[-1]['packets'], captured_packets=delta(92),
               atc_hits=hits, atc_misses=misses, atc_hit_pct=100*hits/(hits+misses) if hits+misses else '',
               decoded_hint_drops=delta(76), busy_address_cycles=delta(86), accepted_writes=delta(63),
               timed_push_gb_s=writes * 64 / (window[-1]['time_ns'] - window[0]['time_ns']),
               progress_intervals=len(window)-1)
    for i in range(2):
        out[f'sampled_peak_reads_{i}'] = max((p['95'] >> (10*i)) & 1023 for p in progress)
    if info['commit'] == scaling.FID1:
        expected = (scaling.SIGNATURE, a['106'], a['107'])
        require(all((p['105'], p['106'], p['107']) == expected for p in (a, *progress, b)),
                'Figure 12 needs FID1 in VA mode with an unchanged feature table')
    if info['commit'] in (BUILD_A, scaling.FID1):
        require(delta(104) == 0 and delta(96) == delta(92) + delta(97) == events[-1]['packets'],
                'Accepted hint accounting failed')
        require(delta(98) + delta(101) == delta(63), 'Physical W handshakes do not match CMD-P')
        out.update(accepted_packets=delta(96), busy_packet_drops=delta(97), unpaired_aw=delta(104))
        for i in range(2):
            for j, key in enumerate(('w_beats', 'w_stalls', 'w_unused_ready')):
                out[f'port{i}_{key}'] = delta(98 + 3*i + j)
    return out


def check_case(info, row):
    for snap in (info['before'], info['after']):
        require((snap['10'], snap['15'], snap['16'], snap['64']) ==
                (info['buffers']['source_pa'], 0, 8 << 30, info['buffers']['hint_pa'] + 4096),
                'Source guard or hint address changed')
    require(info['row'] == row and info['rc'] == 0 and info['boot'] == info['end_boot'], 'Invalid case')
    for clock in (info['clock_before'], info['clock_after']):
        require(cores_locked_at_2ghz(clock) and clock['boost'] == '0', 'CPU frequency changed')
    for key in ('prefetch_before', 'prefetch_after'):
        values = info[key]
        require(set(map(int, values)) == set(range(32)) and
                all(v & HWPF_MASK == (0 if row['hwpf'] else HWPF_MASK) for v in values.values()),
                'Wrong prefetch mode on one or more cores')


def read_case(folder, row):
    info = json.loads((folder / 'counters.json').read_text())
    events = [json.loads(line) for line in (folder / 'bench.jsonl').read_text().splitlines()]
    with (folder / 'progress.tsv').open() as stream:
        trace = [{k: int(v) for k, v in p.items()} for p in csv.DictReader(stream, delimiter='\t')]
    check_case(info, row)
    values = samples(row, events)
    expected_pa = info['buffers']['source_pa' if row['node'] else 'local_pa']
    require(events[0]['pa'] == expected_pa, 'Wrong physical arena')
    extra = counters(row, events, info, trace)
    metrics = {k: mean(v[k] for v in values) for k in ('ns_per_chase', 'mops_s', 'cpu_gb_s') if values[0][k] != ''}
    return dict(**row, **metrics, **extra, verified='PASS'), values


def collect(root, exp, *, verify_only=False):
    root = Path(root)
    meta = json.loads((root / 'run.json').read_text())
    rows = list(matrix(exp, meta['case'], meta['mib']))
    with (root / 'matrix.tsv').open() as stream:
        planned = list(csv.DictReader(stream, delimiter='\t'))
    require(len(rows) > 0 and planned == [{k:str(v) for k,v in r.items()} for r in rows],
            'Matrix differs from requested sweep')
    require(meta['kernel'] in (KERNEL, CURRENT_KERNEL) and meta['experiment'] == exp,
            'Wrong kernel or experiment')
    if meta['commit'] == scaling.FID1:
        require(meta['programming']['commit'] == meta['commit'], 'Wrong FPGA receipt')
        scaling.validate_receipt(meta['programming'], [], BUILD_A)
    setup = json.loads((root / 'setup/report.json').read_text())
    require(setup['status'] == 'PASS' and setup['boot_id'] == meta['boot'] and
            setup['selector'] == 1 and setup['placement']['local']['node'] == 0
            and setup['placement']['cxl']['node'] == 1 and all(setup['checks'].values()), 'Bad setup')
    post = json.loads((root / 'postflight.json').read_text())
    hw.require_checks(hw.configuration_checks(post))
    require(post['boot_id'] == meta['boot'] and post['kernel'] == meta['kernel']
            and post['host'] == meta['host'] and post['csr']['95'] == IDLE
            and post['source_pa'] == setup['placement']['source_pa']
            and post['hint_pa'] == setup['placement']['hint_pa'], 'Invalid final host or FPGA state')
    results, timed = [], []
    for row in rows:
        folder = root / 'raw' / label(row)
        info = json.loads((folder / 'counters.json').read_text())
        require(info['boot'] == meta['boot'] and info['buffers'] == setup['placement']
                and info['commit'] == meta['commit'] and info['binary'] == meta['binary'], 'Mixed captures')
        result, values = read_case(folder, row)
        results.append(result)
        timed.extend(values)
    for name, data in ((FILES[exp], results), ('samples.csv', timed)):
        if verify_only:
            with (root / name).open() as f:
                require(list(csv.DictReader(f)) == [{k:str(v) for k,v in r.items()} for r in data],
                        f'{name} differs from raw measurements')
        else:
            with (root / name).open('w') as f:
                table(f, data)
    return results
