"""Read-only CMD-P sweep validation and versioned publication for run_cmdp.py."""
from contextlib import redirect_stdout
import csv
from datetime import datetime
import json
import math
import os
from pathlib import Path
import shutil
import sys
from statistics import mean
import tempfile
from zoneinfo import ZoneInfo

from run_cmdc import require, table
LIB = str(Path(__file__).resolve().parents[1] / 'cmdp')
if LIB not in sys.path:
    sys.path.insert(0, LIB)
import app_validate
import cmdp_host as hw
import scaling
import validate as micro


def read(path):
    with path.open(newline='') as stream:
        return list(csv.DictReader(stream, delimiter='\t' if path.suffix == '.tsv' else ','))


def digests(sweep):
    return {str(p.relative_to(sweep)): hw.sha256(p) for p in sorted(sweep.rglob('*')) if p.is_file()}


def validate(sweep, exp, matrix, config=None):
    panel = exp[4:]
    meta = json.loads((sweep / 'run.json').read_text())
    require(meta['experiment'] == panel and meta['status'] == 'PASS' and meta['host'] == 'janux-spr4',
            f'Incomplete or wrong SPR4 sweep at {sweep}')
    require(read(sweep / 'matrix.tsv') == matrix, f'{sweep} does not match the requested {exp} matrix')
    if config:
        require(meta['boot'] == config['boot'] and meta['kernel'] == config['kernel']
                and meta['scripts_sha256'] == config['manifests']['scripts']
                and meta['software_sha256'] == config['manifests']['software']
                and meta['commit'] == config['commit'], f'{sweep} differs from campaign configuration')
    checkpoint = sweep.parent / 'completed.json'
    if checkpoint.exists():
        entry = json.loads(checkpoint.read_text())
        require(entry['sweep'] == sweep.name and entry['cases'] == len(matrix)
                and entry['sha256'] == digests(sweep), f'Checkpoint mismatch at {sweep}')
    # Recompute from counters and native logs. Never regenerate a missing CSV
    # or touch a saved sweep, including when the archive is writable.
    collector = micro if panel in micro.FILES else app_validate
    results = collector.collect(sweep, panel, verify_only=True)
    finished = read(sweep / 'completed.tsv')
    key = 'case_size' if collector is micro else 'case_input'
    require([r[key] for r in finished] == [collector.label(r) for r in results] and
            all(0 < float(r['seconds']) < math.inf for r in finished), 'Incomplete case log')
    samples = read(sweep / 'samples.csv')
    require(len(results) == len(matrix) and len(samples) == sum(int(r['samples']) for r in matrix),
            'Missing cases or samples')
    return {micro.FILES.get(panel, 'latency.csv'): results, 'samples.csv': samples}


def aggregate(panel, matrices, keys):
    """Equal weight per iteration. Take ratios after averaging elapsed time."""
    metrics = {'12a': ('ns_per_chase',), '12b': ('mops_s', 'cpu_gb_s')}.get(panel, ('seconds',))
    points = []
    for aligned in zip(*matrices, strict=True):
        point = {k:aligned[0][k] for k in keys}
        require(all(all(r[k] == point[k] for k in keys) for r in aligned), 'Misaligned iterations')
        for metric in metrics:
            values = [r[metric] for r in aligned]
            require(all(0 < n < math.inf for n in values), 'Invalid ' + metric)
            point[metric] = mean(values)
        if 'seconds' in point:
            point['us_per_query'] = point['seconds'] * 1e6 / point['queries']
        points.append(dict(point, iterations=len(matrices)))
    if panel not in micro.FILES:
        scaling.normalize(points)
    return points


def draw(panel, points, path):
    if panel in micro.FILES:
        import figure
        figure.render(points, panel, path)
    else:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        import app_figure
        app_figure.render(plt, points, panel, path)


def export(exp, sweeps, runs, matrix, results, origin):
    panel = exp[4:]
    summary = micro.FILES.get(panel, 'latency.csv')
    meta = [json.loads((p / 'run.json').read_text()) for p in sweeps]
    require(len({(m['boot'], m['start']) for m in meta}) == len(sweeps), 'Repeated capture')
    require(len({(m['kernel'], m['commit'], m['binary']) for m in meta}) == 1,
            'Cannot average different kernels, FPGA images or benchmark binaries')
    llvm = origin.startswith('llvm-')
    require(all(m.get('backend', 'manual') == ('llvm' if llvm else 'manual') for m in meta),
            'Use the matching manual or LLVM launcher to replay these sweeps')
    points = aggregate(panel, [run[summary] for run in runs], matrix[0].keys())
    data = results / (exp + '-data')
    if llvm:
        for point in points:
            point['backend'] = 'llvm'
    current = data / 'latest/source.json'
    if current.is_file():
        require(json.loads(current.read_text()).get('backend', 'manual') == ('llvm' if llvm else 'manual'),
                'Use separate output folders for manual and LLVM results')
    require(not data.is_symlink(), f'Expected a directory at {data}')
    data.mkdir(parents=True, exist_ok=True)
    names = (summary, 'samples.csv', 'plot-values.csv', 'source.json', 'SHA256SUMS')
    links = {data / name: Path('latest') / name for name in names}
    links[results / (exp + '-result.png')] = Path(data.name) / 'latest/result.png'
    now = datetime.now(ZoneInfo('America/Chicago'))
    version = data / (origin + '-' + now.strftime('%Y%m%dT%H%M%S%f%z'))
    links[data / 'latest'] = version.name
    for path in links:
        require(not path.exists() or path.is_symlink(), f'Preserving unmanaged file {path}')
    with tempfile.TemporaryDirectory(prefix='.draft-', dir=data) as tmp:
        draft = Path(tmp)
        for i, sweep in enumerate(sweeps, 1):
            folder = draft / f'iteration-{i}'
            folder.mkdir()
            for name in ('run.json', 'matrix.tsv', 'completed.tsv', summary, 'samples.csv'):
                shutil.copyfile(sweep / name, folder / name)
            (folder / 'raw').symlink_to(os.path.relpath(sweep, folder), target_is_directory=True)
        for name in (summary, 'samples.csv'):
            combined = [dict(row, iteration=i) for i, run in enumerate(runs, 1) for row in run[name]]
            (draft / name).write_text(table(combined, ','))
        (draft / 'plot-values.csv').write_text(table(points, ','))
        # Native plotters print their temporary destination. Report only the
        # stable path to the user after committing the complete publication.
        with redirect_stdout(None):
            draw(panel, points, draft / 'result.png')
        source = dict(experiment=exp, origin=origin, created=now.isoformat(), iterations=len(runs),
                      sweeps=list(map(str, sweeps)), kernel=meta[0]['kernel'], commit=meta[0]['commit'],
                      aggregation='Mean per case across iterations. Speedup uses the ratio of mean times.')
        if llvm:
            source.update(backend='llvm', binary=meta[0]['binary'], proof_sha256=meta[0]['proof_sha256'])
        (draft / 'source.json').write_text(json.dumps(source, indent=2) + '\n')
        with (draft / 'SHA256SUMS').open('x') as out:
            for path in sorted(draft.rglob('*')):
                if path.is_file() and path.name != 'SHA256SUMS':
                    print(hw.sha256(path), ' ' + str(path.relative_to(draft)), file=out)
        draft.chmod(0o755)
        draft.rename(version)
    # CSVs and the plot follow one pointer. Switch it last and retain older versions.
    for path, target in links.items():
        tmp_link = path.with_name(f'.{path.name}.{os.getpid()}')
        tmp_link.symlink_to(target)
        tmp_link.replace(path)
    print(f'Published {version} and {results / exp}-result.png', flush=True)
