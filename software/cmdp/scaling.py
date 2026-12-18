"""Figure 14 workload selection and shared application packet and receipt checks."""
from pathlib import Path
import json

from cmdp_host import require

FID1 = '057af6f10449891869e37b4475d4c20b7f1bdcc8'
FID1_POF = 'd9132506cbeadbb5374b1ad8da23004bd7d33ecf610ddc082102a54b5ae27c69'
SIGNATURE = 0x4649443100000000
DEGREES = (32, 48, 64)
THREADS = (1, 2, 4)
PANELS = {'14a': 'hnsw', '14b': 'merci'}
EXPERIMENTS = ('14', *PANELS)
MODES = {'hnsw': ('none', 'hw+sw', 'cmd-p'), 'merci': ('none', 'hwpf', 'cmd-p')}
# Figure 13a accepted every packet and verified the same 100,000 ordered queries.
HNSW_PACKETS = {16:5476430, 32:11034785, 48:16205379, 64:20602811}
# Full-list counts differ for d256. These come from the verified Figure 13a capture.
HNSW_PACKETS_256 = {16:5442280, 32:11073422, 48:16531589, 64:21630108}
# Counts from the 4T confirmation runs, independently checked against each
# worker's neighbor list lengths. These count stores before busy drops.
WINDOW_PACKETS = {32:4450220, 48:4592096, 64:4537840}


def lengths(total, threads):
    q, r = divmod(total, threads)
    return [q + int(i < r) for i in range(threads)]


def expected_packets(row):
    if not row['cmdp']:
        return 0
    if row['m']:
        if row.get('policy') == 'n16-p3':
            return WINDOW_PACKETS[row['m']]
        counts = HNSW_PACKETS_256 if row['dimension'] == 256 else HNSW_PACKETS
        return counts[row['m']]
    n = row['queries']
    if row['hint_format'] == 'fid1':
        # A partially filled final packet belongs only to its issuing worker.
        n = sum((size+1)//2 for size in lengths(n, row['threads']))
    return n * row['samples']


def matrix(inputs, *, exp='14', app=None, m=None, dataset=None, case=None, threads=None,
           merci_format='fid1', merci_passes=None, pilot=False):
    if exp not in EXPERIMENTS or (exp in PANELS and app is not None):
        raise ValueError('Select the application using the panel name')
    if exp == '14a' and m is not None and m not in DEGREES:
        raise ValueError('14a supports the measured d128 graphs M32, M48 and M64')
    if merci_passes is None:
        merci_passes = 1 if pilot or exp == '14b' else 10
    if ((app and app not in MODES) or (m and m not in HNSW_PACKETS)
            or (dataset and dataset not in ('books','clothing','kitchen'))
            or (threads and not set(threads).issubset(THREADS))
            or merci_format not in ('va','fid1','both') or merci_passes not in (1,10)):
        raise ValueError('Invalid experiment 14 options')
    if (m and dataset) or (m and app == 'merci') or (dataset and app == 'hnsw'):
        raise ValueError('Choose an HNSW degree or a MERCI dataset')
    if pilot and (app or case or m or dataset or threads or merci_passes != 1):
        raise ValueError('A pilot uses the default inputs, all thread counts and one pass')
    if threads and len(threads) != len(set(threads)):
        raise ValueError('Duplicate thread count')
    app = PANELS.get(exp, app)
    degrees = (32,) if pilot else (m,) if m else DEGREES
    datasets = ('kitchen',) if pilot else (dataset,) if dataset else ('books','clothing','kitchen')
    tasks = [('hnsw', f'd128-m{degree}', degree) for degree in degrees] if not dataset else []
    if not m:
        tasks += [('merci', key, 0) for key in datasets]
    for name, key, degree in tasks:
        if (app and app != name) or (case and case not in MODES[name]):
            continue
        for n in THREADS:
            if threads and n not in threads:
                continue
            for mode in MODES[name]:
                if case and mode not in ('none', case):
                    continue
                push = mode == 'cmd-p'
                formats = ('va',) if degree or not push else (
                    ('va','fid1') if merci_format == 'both' else (merci_format,))
                for fmt in formats:
                    row = dict(experiment=exp, app=name, case=mode, dataset=key,
                               dimension=128 if degree else 64, m=degree, cpu=0, threads=n,
                               worker_cpus=','.join(map(str, range(n))), node=1, membind=0,
                               hwpf=int(mode in ('hwpf','hw+sw')), swpf=int(mode == 'hw+sw'),
                               cmdp=int(push), hint_format=fmt if push else 'off',
                               lines=(9 if degree else 4) if push else 0,
                               lead_queries=4 if push and not degree else 0,
                               queries=inputs[key]['queries'], samples=1 if degree else merci_passes)
                    if exp == '14a':
                        tuned = push and n == 4
                        row.update(policy='n16-p3' if tuned else 'full' if push else 'off',
                                   first=16 if tuned else 0, cap=3 if tuned else 0)
                    row['expected_packets'] = expected_packets(row)
                    yield row


def worker_options(row):
    if row['experiment'] == '13a':
        return []
    args = [str(row['samples']), 'fid1' if row['hint_format'] == 'fid1' else 'va']
    if row['experiment'] == '13b':
        return args
    args.insert(0, str(row['threads']))
    if row['experiment'] == '14a':
        args.append(row['policy'])
    return args


def check_selection(row, selection, workers):
    """Reconstruct complete packets from the raw degree histogram per worker."""
    first, cap = row['first'], row['cap']
    require(selection == dict(first=first, cap=cap, stride=524+8*row['m'], evict=8 << 30),
            'Unexpected neighbor selection, graph stride or cache flush')
    require([w['worker'] for w in workers] == list(range(row['threads'])), 'Missing hint counters')
    total = full = 0
    for w in workers:
        counts = {int(k[1:]): v for k,v in w.items() if k.startswith('d')}
        require(all(0 <= d <= 2*row['m'] and v > 0 for d,v in counts.items())
                and bool(counts) == bool(row['cmdp']), 'Invalid neighbor list histogram')
        raw = sum(v*((d+1)//8) for d,v in counts.items())
        sent = sum(v*min(cap, max(0, (d+1-first)//8)) for d,v in counts.items()) if cap else raw
        require(w['sent'] == sent, 'Host packet count differs from neighbor list lengths')
        total += sent
        full += raw
    require(total == expected_packets(row) and full == HNSW_PACKETS[row['m']]*row['cmdp'],
            'HNSW traversal or selection changed')


def validate_receipt(data, rows, build_a):
    require(data.get('target') == 'SPR4' and data.get('programmer_success') is True
            and data.get('returncode') == 0, 'Expected a successful SPR4 programming receipt')
    if data.get('commit') == FID1:
        require(data.get('pof_sha256') == FID1_POF, 'Wrong FID1 POF digest')
    else:
        require(data.get('commit') == build_a and len(bytes.fromhex(data['pof_sha256'])) == 32
                and all(row['hint_format'] != 'fid1' for row in rows),
                'FID1 requires the 057af6f image and receipt. Build A supports VA only.')


def programming(path, rows, build_a):
    if path is None:
        path = Path(__file__).resolve().parents[2]/'assets/cmdp/fid1.programmer.json'
    data = json.loads(path.read_text())
    validate_receipt(data, rows, build_a)
    return data


def check_workers(row, windows, workers):
    n = row['threads']
    require(len(workers) == n*len(windows), 'Wrong number of worker records')
    for repeat, win in enumerate(windows):
        group = workers[repeat*n:(repeat+1)*n]
        start = 0
        for index, (size, log) in enumerate(zip(lengths(row['queries'], n), group)):
            require((log['repeat'], log['worker']) == (repeat, index)
                    and log['cpu_begin'] == log['cpu_end'] == index
                    and log['first'] == start and log['limit'] == start + size
                    and log['begin_ns'] < log['end_ns'], 'Worker moved, skipped or repeated queries')
            start += size
        require(start == row['queries'] and min(p['begin_ns'] for p in group) == win['begin_ns']
                and max(p['end_ns'] for p in group) == win['end_ns']
                and max(p['begin_ns'] for p in group) < min(p['end_ns'] for p in group),
                'Workers did not overlap or elapsed time is inconsistent')


def normalize(results):
    """Use elapsed time for a fixed amount of work at the same concurrency."""
    controls = {(r['dataset'], r['threads']):r['seconds'] for r in results if r['case']=='none'}
    for row in results:
        key = (row['dataset'], row['threads'])
        require(key in controls and row['seconds'] > 0, 'Missing matching no-prefetch run')
        row['queries_per_second'] = row['queries']/row['seconds']
        row['speedup_vs_none'] = controls[key]/row['seconds']
    return results
