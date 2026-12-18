"""Figures 13 and 14 matrix and validation, usable on a copy of the raw files."""
import csv
import json
from pathlib import Path
from statistics import mean

import cmdp_host as hw
import scaling
from setup import CURRENT_KERNEL
from cmdp_host import require
from validate import BUILD_A, CPU, IDLE, KERNEL, MASK, check_case, check_diag, table

INPUTS = json.loads((Path(__file__).resolve().parents[2] / 'assets/cmdp/inputs.json').read_text())
MODES = {'13a': ('none', 'hwpf', 'swpf', 'hw+sw', 'cmd-p'), '13b': ('none', 'hwpf', 'cmd-p')}
DIMS = (128, 256)
DEGREES = (16, 32, 48, 64)
DATASETS = ('books', 'clothing', 'kitchen')


def matrix(exp, case=None, dimension=None, m=None, dataset=None, *, legacy=False, **options):
    if exp in scaling.EXPERIMENTS:
        yield from scaling.matrix(INPUTS, exp=exp, case=case, m=m, dataset=dataset, **options)
        return
    hnsw = exp == '13a'
    fmt = options.pop('merci_format', 'fid1')
    passes = options.pop('merci_passes', 1)
    if options or fmt not in ('fid1','va') or passes not in (1,10):
        raise ValueError('Invalid Figure 13 options')
    inputs = ([(f'd{d}-m{degree}', d, degree) for d in DIMS for degree in DEGREES]
              if hnsw else [(key, 64, 0) for key in DATASETS])
    for key, d, degree in inputs:
        if ((dataset and dataset != key) or (dimension and dimension != d) or (m and m != degree)):
            continue
        for mode in MODES[exp]:
            if (legacy and mode == 'none') or (case and case != mode):
                continue
            push = mode == 'cmd-p'
            row = dict(experiment=exp, case=mode, dataset=key, dimension=d, m=degree,
                       cpu=CPU, threads=1, node=1, membind=0, hwpf=int(mode in ('hwpf', 'hw+sw')),
                       swpf=int(mode in ('swpf', 'hw+sw')), cmdp=int(push),
                       lines=(d//16 + int(hnsw)) if push else 0, lead_queries=4 if push and not hnsw else 0,
                       queries=INPUTS[key]['queries'], samples=1 if hnsw else 10 if legacy else passes)
            if not legacy:
                row['hint_format'] = ('va' if hnsw else fmt) if push else 'off'
                row['expected_packets'] = scaling.expected_packets(row)
            yield row


def label(row):
    if row['experiment'] in scaling.EXPERIMENTS:
        suffix = '-' + row['hint_format'] if row['cmdp'] else ''
        return f"{row['dataset']}-{row['threads']}t-{row['case']}{suffix}"
    return row['dataset'] + '-' + row['case']


def reference(exp, assets):
    """Read recorded one-pass means for plotting, separate from raw sweep validation."""
    assets = Path(assets)
    path = assets / 'reference' / ('exp-' + exp) / 'reference_latency.csv'
    require(path.is_file() and (assets / 'SHA256SUMS').is_file(),
            'Expected an external assets directory with reference tables and SHA256SUMS')
    hashes = dict(s.split('  ', 1)[::-1] for s in (assets/'SHA256SUMS').read_text().splitlines())
    require(hw.sha256(path) == hashes.get('./' + str(path.relative_to(assets))),
            'Reference table checksum mismatch')
    plan = list(matrix(exp, **({'merci_passes':1} if exp == '14b' else {})))
    with path.open() as stream:
        saved = list(csv.DictReader(stream))
    expected = {'13a': 40, '13b': 9, '14a': 27, '14b': 27}
    require(len(saved) == len(plan) == expected[exp], 'Expected one complete recorded panel')
    for row, old in zip(plan, saved):
        require(all(old[k] == str(v) for k,v in row.items()
                    if k not in ('experiment', 'policy', 'first', 'cap'))
                and old['verified'] == 'PASS' and int(old['accepted_packets']) == row['expected_packets']
                and old['answers_sha256'] == INPUTS[row['dataset']]['answers_sha256'],
                'Recorded case differs from the one-pass plan')
        if exp == '14a' and row['cmdp']:
            require(old['policy'] == row['policy'] and int(old['first'] or 0) == row['first']
                    and int(old['cap'] or 0) == row['cap'], 'Wrong recorded HNSW policy')
        row['seconds'] = float(old['seconds'])
        if exp in MODES:
            require(old['experiment'] == exp and row['seconds'] > 0, 'Wrong Figure 13 reference')
            row['us_per_query'] = float(old['us_per_query'])
            require(abs(row['us_per_query'] - 1e6*row['seconds']/row['queries']) < 1e-9,
                    'Reference latency differs from the recorded elapsed time')
    scaling.normalize(plan)
    require(all(abs(r['speedup_vs_none'] - float(s['speedup_vs_none'])) < 1e-10
                for r,s in zip(plan,saved)), 'Wrong recorded normalization')
    return plan


def records(text, tag):
    for line in text.splitlines():
        if line.startswith(tag + ' '):
            yield {k: int(v) for k, v in (field.split('=', 1) for field in line.split()[1:])}


def read_log(text, row, info):
    ref = INPUTS[row['dataset']]
    hnsw = bool(row['m'])
    prefix = 'HNSW' if hnsw else 'MERCI'
    multi = row['experiment'] in scaling.EXPERIMENTS
    mapping, = records(text, 'APP14' if multi else 'APP13')
    run, = records(text, prefix + '_RUN')
    windows = list(records(text, prefix + '_WINDOW'))
    va, pa = mapping['va'], mapping['pa']
    require(pa == info['buffers']['source_pa'] and pa <= va <= (1 << 48) - (8 << 30)
            and va % 4096 == 0 and mapping['csr66'] == (va - pa if row['cmdp'] else 0),
            'Wrong mapping or VA to PA offset')
    require(all(mapping[k] == row[k] for k in ('cpu', 'hwpf', 'swpf', 'cmdp')), 'Wrong worker mode')
    require(run['dimension'] == row['dimension'] and run['queries'] == ref['queries'], 'Wrong input')
    if hnsw:
        require(run == dict(dimension=row['dimension'], m=row['m'], queries=row['queries'], k=5, ef=10,
                            vector_lines=row['dimension']//16 + 1, query_node=0, links_node=0, lead=0),
                'HNSW layout, placement or policy changed')
        if row['experiment'] == '14a':
            selection, = records(text, 'SELECTION')
            scaling.check_selection(row, selection, list(records(text, 'HINTS')))
    else:
        size = run['arena_bytes']
        table_va = run['table_va']
        require(all(run[k] == ref[k] for k in ('features', 'lookups', 'hints_per_pass')) and
                (run['lead'], run['lines'], run['adaptive'], run['fence_each']) == (4, 4, 0, 0) and
                0 < size <= 8 << 30 and va < table_va and table_va + (ref['features']+1)*256 <= va + size
                and table_va % 4096 == ref['table_offset_in_page'], 'MERCI layout or policy changed')
    require(len(windows) == row['samples'], 'Missing timed passes')
    if multi:
        scaling.check_workers(row, windows, list(records(text, 'WORKER')))
    if not hnsw:
        if row['experiment'] == '13b' and 'hint_format' in row:
            require(run.get('paired_ids') == int(row['hint_format'] == 'fid1'), 'Wrong MERCI sender')
        mapping['table_va'] = run['table_va']
    end = 0
    for i, w in enumerate(windows):
        require(w['repeat'] == i and (multi or w['cpu_begin'] == w['cpu_end'] == CPU)
                and end < w['begin_ns'] < w['end_ns'], 'Invalid pass timing or affinity')
        end = w['end_ns']
    return mapping, windows


def counters(row, info, mapping, windows, progress):
    a, b = info['before'], info['after']
    push = row['cmdp']
    multi = row['experiment'] in scaling.EXPERIMENTS
    paired = row.get('hint_format') == 'fid1'
    extended = info['commit'] in (BUILD_A, scaling.FID1)
    require(not paired or info['commit'] == scaling.FID1, 'ID mode requires FID1')
    if info['commit'] == scaling.FID1:
        require(a['105'] == b['105'] == scaling.SIGNATURE
                and a['106'] == b['106'] and a['107'] == b['107'], 'FID1 state was not restored')
    hnsw = bool(row['m'])
    ref = INPUTS[row['dataset']]
    def delta(i):
        return (b[str(i)] - a[str(i)]) & MASK

    for snap in (a, b):
        require(snap['95'] == IDLE and snap['60'] == snap['18'] == 0 and snap['68'] & 0x1ff07 == 5,
                'Outstanding traffic, sticky fault or incomplete drain')
    for i in (62, 74, 75, 77, 78, 79, 80, 87, 88):
        require(delta(i) == 0, f'Abort, PA, ATC or engine error at CSR {i}')
    hits, misses, packets, writes = (delta(i) for i in (69, 70, 92, 63))
    require(misses == delta(71) + delta(72) and delta(72) == delta(73) and delta(89) == (16 if paired else 8)*packets,
            'Incomplete ATC or hint decoder accounting')
    if push:
        require(min(hits, misses, packets, writes) > 0, 'Missing CMD-P traffic or cold misses')
    else:
        require(not any(delta(i) for i in (63, 69, 70, 76, 92)) and not any(p['60'] for p in progress),
                'Unexpected CMD-P activity in CPU control')
    extra = dict(captured_packets=packets, atc_hits=hits, atc_misses=misses,
                 atc_hit_pct=100*hits/(hits+misses) if push else '', decoded_hint_drops=delta(76),
                 accepted_writes=writes)
    busy_drops = 0
    if extended:
        busy_drops = delta(97)
        require(delta(104) == 0 and delta(96) == packets + busy_drops
                and delta(98) + delta(101) == writes, 'Packet or AXI write accounting failed')
        require((min(delta(98), delta(101)) > 0 if push else delta(96) == 0),
                'Missing port activity or unexpected hint traffic')
        if 'expected_packets' in row:
            require(delta(96) == row['expected_packets'] == scaling.expected_packets(row), 'Missing or extra host packets')
        elif not hnsw:
            require(delta(96) == row['queries'] * row['samples'] * push, 'MERCI packet count changed')
        extra.update(accepted_packets=delta(96), busy_packet_drops=busy_drops,
                     port0_writes=delta(98), port1_writes=delta(101))
    if push and (hnsw or extended):
        # HNSW always emits complete packets. MERCI can use just one lane.
        lines = row['lines']
        hints = 8*packets if hnsw else ref['hints_per_pass'] * row['samples']
        low = hints - delta(76) - (0 if hnsw else (16 if paired else 8)*busy_drops)
        high = hints - delta(76) - (0 if hnsw else busy_drops)
        require(low <= hits+misses <= 2*high, 'Missing or excess translation fragments')
        require((low-misses)*lines <= writes <= high*lines-misses, 'Unexpected line count')
        if not hnsw and not busy_drops and not delta(76):
            require(hits+misses == hints + ref['page_splits']*row['samples'], 'Wrong 4 KiB split count')
    require(progress and progress[0]['time_ns'] <= windows[0]['begin_ns']
            and windows[-1]['end_ns'] <= progress[-1]['time_ns'], 'Missing sample coverage')
    require(all(0 < y['time_ns']-x['time_ns'] < 600000000 for x,y in zip(progress,progress[1:])),
            'Counter sampling gap')
    for p in progress:
        check_diag(p['95'])
        require(p['msr'] & hw.HWPF_MASK == (0 if row['hwpf'] else hw.HWPF_MASK), 'HWPF changed')
        if multi:
            require(all(p[f'msr{i}'] & hw.HWPF_MASK == (0 if row['hwpf'] else hw.HWPF_MASK)
                        for i in range(1,row['threads'])), 'Worker prefetch state changed')
    values = []
    for window in windows:
        start, stop = window['begin_ns'], window['end_ns']
        trace = [p for p in progress if start <= p['time_ns'] <= stop]
        require(len(trace) >= 5, 'Too few timed samples')
        require(all(p['60'] == push << 31 and (not push or p['66'] == mapping['csr66']) for p in trace),
                'Admission or translation offset changed')
        if info['commit'] == scaling.FID1:
            expected = (scaling.SIGNATURE | int(paired), mapping['table_va'] if paired else a['106'],
                        (ref['features'] << 32) | 4 if paired else a['107'])
            require(all((p['105'],p['106'],p['107']) == expected for p in trace),
                    'Timed FID1 format, base or row mismatch')
        require(not push or all(x['63'] != y['63'] for x,y in zip(trace,trace[1:])), 'Engine stopped')
        elapsed = stop - start
        timed = (trace[-1]['63'] - trace[0]['63']) & MASK
        values.append(dict(dataset=row['dataset'], case=row['case'], sample=window['repeat']+1,
                           seconds=elapsed/1e9, us_per_query=elapsed/1000/row['queries'],
                           timed_push_gb_s=64*timed/(trace[-1]['time_ns']-trace[0]['time_ns'])))
    if not multi and 'hint_format' in row:
        for sample in values:
            sample['hint_format'] = row['hint_format']
    if multi:
        for sample in values:
            sample.update(threads=row['threads'], hint_format=row['hint_format'], app=row['app'])
            if row['experiment'] == '14a':
                sample.update(policy=row['policy'], first=row['first'], cap=row['cap'])
        extra.update(peak_reads_0=max(p['95'] & 1023 for p in progress),
                     peak_reads_1=max((p['95'] >> 10) & 1023 for p in progress))
    return extra, values


def read_case(folder, row):
    info = json.loads((folder / 'counters.json').read_text())
    check_case(info, row)
    if 'hint_format' in row:
        cmd = info['command']
        require(cmd[:4] == ['numactl','--all',f"--physcpubind={row['cpu']}",'--membind=0']
                and cmd[5:8] == [row['experiment'], row['case'], str(info['buffers']['source_pa'])]
                and cmd[10:] == [str(row['dimension']), str(row['m']), *scaling.worker_options(row)],
                'Wrong CPU, NUMA binding or worker arguments')
    ref = INPUTS[row['dataset']]
    require(info['input_sha256'] == ref['sha256'], 'Unexpected input hash')
    answers = folder / 'answers.bin'
    size = 80 if bool(row['m']) else 4
    require(answers.stat().st_size == size*row['queries'] and
            hw.sha256(answers) == ref['answers_sha256'], 'Application answers differ from fpga_test')
    mapping, windows = read_log((folder / 'bench.log').read_text(), row, info)
    with (folder / 'progress.tsv').open() as stream:
        progress = [{k:int(v) for k,v in s.items()} for s in csv.DictReader(stream, delimiter='\t')]
    extra, values = counters(row, info, mapping, windows, progress)
    metrics = {k: mean(v[k] for v in values) for k in ('seconds', 'us_per_query', 'timed_push_gb_s')}
    return dict(**row, **metrics, **extra, answers_sha256=ref['answers_sha256'], verified='PASS'), values


def collect(root, exp, *, finishing=False, verify_only=False):
    root = Path(root)
    meta = json.loads((root/'run.json').read_text())
    # Accept earlier sweep formats without a no-prefetch case or packet-format columns.
    legacy = exp in MODES and 'figure13_version' not in meta
    if exp in MODES and not legacy:
        require(meta['figure13_version'] == 2, 'Unsupported Figure 13 recording')
    kernels = (KERNEL,) if legacy else (KERNEL, CURRENT_KERNEL)
    require(meta['experiment'] == exp and meta['kernel'] in kernels and
            meta['status'] == ('RUNNING' if finishing else 'PASS'), 'Wrong experiment or unfinished run')
    rows = list(matrix(exp, legacy=legacy, **meta['filters']))
    if not legacy:
        scaling.validate_receipt(meta['programming'], rows, BUILD_A)
        require(meta['host'] == 'janux-spr4' and len(bytes.fromhex(meta['binary'])) == 32,
                'Wrong SPR4 host or missing binary digest')
        require(meta['programming']['commit'] == meta['commit'], 'Programming mismatch')
    with (root/'matrix.tsv').open() as stream:
        planned = list(csv.DictReader(stream, delimiter='\t'))
    require(rows and planned == [{k:str(v) for k,v in r.items()} for r in rows], 'Unexpected matrix')
    setup = json.loads((root/'setup/report.json').read_text())
    post = json.loads((root/'postflight.json').read_text())
    require(setup['status'] == 'PASS' and setup['boot_id'] == meta['boot'] == post['boot_id']
            and setup['selector'] == 1 and setup['placement']['cxl']['node'] == 1
            and all(setup['checks'].values()), 'Bad SPR4 setup')
    hw.require_checks(hw.configuration_checks(post))
    if not legacy:
        require(post['kernel'] == meta['kernel'] and post['host'] == meta['host']
                and post['source_pa'] == setup['placement']['source_pa']
                and post['hint_pa'] == setup['placement']['hint_pa']
                and post['csr']['95'] == IDLE, 'Invalid final host or FPGA state')
    results, timed = [], []
    for row in rows:
        folder = root/'raw'/label(row)
        info = json.loads((folder/'counters.json').read_text())
        require(info['boot'] == meta['boot'] and info['buffers'] == setup['placement']
                and info['commit'] == meta['commit'] and info['binary'] == meta['binary'], 'Mixed captures')
        result, values = read_case(folder, row)
        if not legacy:
            require(json.loads((folder/'result.json').read_text()) == result,
                    'Saved case result differs from the raw measurements')
        results.append(result)
        timed.extend(values)
    if exp in scaling.EXPERIMENTS or (not legacy and any(r['case'] == 'none' for r in results)):
        scaling.normalize(results)
    for name, data in (('latency.csv', results), ('samples.csv', timed)):
        path = root/name
        if verify_only or path.exists():
            with path.open() as stream:
                require(list(csv.DictReader(stream)) == [{k:str(v) for k,v in r.items()} for r in data],
                        f'{name} differs from raw measurements')
        else:
            with path.open('x') as stream:
                table(stream, data)
    return results
