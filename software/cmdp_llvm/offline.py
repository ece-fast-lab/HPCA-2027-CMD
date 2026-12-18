"""Compare the AE's manual packet stream to the compiled worker in ordinary RAM."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import subprocess
import tempfile

import app_runner as app
import app_validate as av
import cmdp_host as hw
from cmdp_host import require
import scaling


def verify_log(text, row, *, live):
    marker, = av.records(text, 'LLVM_WORKER')
    require(marker == dict(guarded=row['cmdp'], swpf=row['swpf']), 'unexpected LLVM specialization')
    if live:
        require(text.count('QUIET snapshots=4') == 1, 'worker did not confirm idle device')
    if not row['m']:
        run, = av.records(text, 'MERCI_RUN')
        require(run['paired_ids'] == row['cmdp'] and run['lead'] == 4 and not run['fence_each'],
                'wrong MERCI sender')
    else:
        hist = list(av.records(text, 'HINTS'))
        selection, = av.records(text, 'SELECTION')
        if row['experiment'] == '14a':
            scaling.check_selection(row, selection, hist)
        else:
            require(selection == dict(first=0, cap=0, evict=8 << 30,
                        stride=4*row['dimension']+8*row['m']+12), 'wrong HNSW layout')
            worker, = hist
            total = sum(count*((int(k[1:])+1)//8) for k,count in worker.items() if k.startswith('d'))
            require(worker['worker'] == 0 and worker['sent'] == total == row['expected_packets'],
                    'wrong full HNSW list count')


def run_one(out, build, row):
    name = row['experiment'] + '-' + app.label(row)
    ref = av.INPUTS[row['dataset']]
    src = app.ASSETS/ref['path']
    packets = {}
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        for exe in (('reference','capture') if row['cmdp'] else ('capture',)):
            dest = Path(tmp)/(exe+'.bin')
            log = out/(name+'-'+exe+'.log')
            cmd = ['numactl', '--all', f"--physcpubind={row['cpu']}", '--membind=0', build/exe,
                   row['experiment'], row['case'], '0', src, dest, str(row['dimension']),
                   str(row['m']), *scaling.worker_options(row)]
            with log.open('x') as stream:
                subprocess.run(cmd, check=True, timeout=600, stdout=stream, stderr=subprocess.STDOUT)
            require(hw.sha256(dest) == ref['answers_sha256'], f'answer mismatch in {log}')
            text = log.read_text()
            if exe == 'capture':
                verify_log(text, row, live=False)
            windows = list(av.records(text, 'HNSW_WINDOW' if row['m'] else 'MERCI_WINDOW'))
            window, = windows
            if row['experiment'] in scaling.EXPERIMENTS:
                scaling.check_workers(row, windows, list(av.records(text,'WORKER')))
            else:
                require(window['cpu_begin'] == window['cpu_end'] == row['cpu'], 'unexpected CPU')
            trace = list(av.records(text, 'TRACE'))
            require([t['worker'] for t in trace] == list(range(row['threads'])) and
                    sum(t['packets'] for t in trace) == row['expected_packets'], f'wrong trace in {log}')
            packets[exe] = trace
    if row['cmdp']:
        require(packets['reference'] == packets['capture'], f'packet mismatch for {name}')
    print('PASS memory', name, row['expected_packets'], 'packets', flush=True)
    return dict(row=row, trace=packets['capture'], sha256=ref['answers_sha256'])


def check_inputs(rows):
    for key in sorted({r['dataset'] for r in rows}):
        ref = av.INPUTS[key]
        require(hw.sha256(app.ASSETS/ref['path']) == ref['sha256'], f'wrong input for {key}')


def run(out, build, rows):
    out.mkdir(parents=True, exist_ok=False)
    check_inputs(rows)
    # HWPF is a CPU MSR changed only during live runs. Avoid duplicating
    # the same CPU code when the software prefetch and push flags match.
    choices = {}
    for r in rows:
        key = (r['experiment'],r['dataset'],r['threads'],r['cmdp'],r['swpf'])
        choices.setdefault(key,r)
    # Two independent teams. Figure 13 is pinned to CPU 16 and 14 to 0–3.
    # Keep the two panel families sequential on their own CPUs.
    def family(prefix):
        return [run_one(out,build,row) for row in choices.values() if row['experiment'].startswith(prefix)]
    with ThreadPoolExecutor(2) as pool:
        results = [r for group in pool.map(family, ('13','14')) for r in group]
    report = dict(cases=len(rows), checked=len(results), binary=hw.sha256(build/'device'),
                  reference=hw.sha256(build/'reference'), capture=hw.sha256(build/'capture'),
                  proof=hw.sha256(build/'device.proof'), traces=results)
    (out/'verified.json').write_text(json.dumps(report,indent=2)+'\n')
    print('PASS',len(results),'distinct software cases covering',len(rows),'hardware cases',flush=True)
