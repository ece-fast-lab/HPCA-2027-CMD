#!/usr/bin/env bash
# Offline package integrity, plan and source checks. No root or hardware access.
set -euo pipefail
ae=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
export PYTHONDONTWRITEBYTECODE=1
(cd "$ae/kernel" && sha256sum -c SHA256SUMS)
(cd "$ae/assets" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/scripts" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/software" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/assets/cmdp" && sha256sum -c --quiet SHA256SUMS)
(cd "$ae/assets/gapbs" && sha256sum -c --quiet SHA256SUMS)
python3 - "$ae" <<'PY'
import ast, csv, io, itertools, json, subprocess, sys
from pathlib import Path
from runpy import run_path
root=Path(sys.argv[1])
scripts=root/'scripts'
software=root/'software'
# The two representations must advertise the same endpoint. Rebuilding
# with --series also checks every intermediate Git tree against upstream.
kernel=root/'kernel'
order=(kernel/'series').read_text().splitlines()
trees=[row.split() for row in (kernel/'series.trees').read_text().splitlines()]
assert order and [p for digest,p in trees]==order and len(set(order))==len(order)
assert all(len(digest)==40 and (kernel/name).is_file() for digest,name in trees)
assert 'expected='+trees[-1][0] in (kernel/'build-kernel.sh').read_text()
assert 'CONFIG_LOCALVERSION="-type2-ab"' in (kernel/'spr4.config').read_text()
abi='6.11.0-mig-offload-no-dbg-snc-type2-ab'
helpers=software/'kernel-helpers'/abi
for path in ['page_migrate.ko','cmdp/buff_test.ko','cmdp/cmdp_local.ko',
             'exp-10d/page_migrate.ko','exp-10d/m5_manager','exp-10d/gups64-r','exp-10d/binaries.sha256']:
    assert (helpers/path).is_file(), path
assert (helpers/'page_migrate.ko').read_bytes() != (helpers/'exp-10d/page_migrate.ko').read_bytes()
for tree in (scripts, software, kernel):
    for line in (tree/'SHA256SUMS').read_text().splitlines():
        _, name=line.split('  ', 1)
        p=tree/name
        if p.suffix == '.sh':
            subprocess.run(['bash','-n',p],check=True)
        elif p.suffix == '.py':
            ast.parse(p.read_text(), filename=str(p))
def plan(*args):
    return list(csv.DictReader(io.StringIO(subprocess.check_output(
        ['bash',scripts/'exp-11/run.sh','--single-sweep','--plan',*args], text=True)), delimiter='\t'))
cases=plan()
key=lambda c: (c['backend'], c['database'], c['outer_pages'], c['workload'])
by_key={key(c):c for c in cases}
assert len(by_key) == len(cases) == 36
for backend, db, b, wl in itertools.product(('ucr-dsa','type2'), ('redis','memcached','tarantool'),
                                            ('64','256','512'), ('au','cu')):
    row=by_key[(backend,db,b,wl)]
    assert plan('--backend',backend,'--db',db,'--batch',b,'--workload',wl) == [row]
    assert row['mode']==('4' if backend=='ucr-dsa' else '82')
    assert (row['target_ops_s'],row['client_threads'],row['records'],row['operations']) == (
        '55000', '6' if db=='memcached' else '8', '6000000', '6000000')
    assert (row['manager_core'],row['manager_cpu_node'],row['manager_memory_node'],
            row['manager_policy'],row['tracker_period']) == ('31','1','1','fixed','32')
for backend,b in itertools.product(('ucr-dsa','type2'), ('64','256','512')):
    data=json.loads(subprocess.check_output(['bash',scripts/'setup/system.sh','--plan','--backend',backend,'--batch',b]))
    assert data['outer_batch']==int(b) and data['copy_mode']==(4 if backend=='ucr-dsa' else 82)
    assert data['cpu_frequency_target_khz'] == 2_000_000
    assert not data['starts_workload'] and data['platform_tuning']==(backend=='type2')
direct=scripts/'setup/diagnostics/test_type2_page_copy.sh'
assert 'pages=4..512' in subprocess.check_output(['bash',direct,'--plan'], text=True)
assert 'pages=65..65' in subprocess.check_output(['bash',direct,'--pages','65','--plan'], text=True)
assert subprocess.run(['bash',direct,'--pages','3','--plan'], capture_output=True).returncode == 2
assert (scripts/'exp-11/collect.py').is_file() and (software/'cmdc/testing_scripts/test_page_mig/summarize.py').is_file()
for wl in ('au','cu'):
    pairs=dict(l.split('=',1) for l in (root/f'assets/ycsb/workloads/workload{wl}').read_text().splitlines() if l and not l.startswith('#') and '=' in l)
    assert pairs['requestdistribution']=='uniform' and int(pairs['operationcount'])==int(pairs['recordcount'])==6_000_000
    assert float(pairs['readproportion'])==(0.5 if wl=='au' else 1) and float(pairs['updateproportion'])==(0.5 if wl=='au' else 0)
exp9 = scripts/'exp-9/run.sh'
def exp9_plan(*args):
    out = subprocess.check_output(['bash', exp9,'--single-sweep','--plan', *args], text=True)
    return list(csv.DictReader(io.StringIO(out), delimiter='\t'))
expected9 = {'ucr-1': ('0', '1'), 'ucr-512': ('0', '512'), 'cpu-unmap-512': ('16', '512'),
             'type2-remap': ('66', '512'), 'type2-both': ('82', '512')}
rows = exp9_plan()
assert len(rows) == 10 and all(r['availability'] == 'available' for r in rows)
for name, (mode, batch) in expected9.items():
    for workload in ('au', 'cu'):
        row, = exp9_plan('--case', name, '--workload', workload)
        assert row in rows and row['mode'] == mode and row['outer_pages'] == batch
    profile = json.loads(subprocess.check_output(['python3',scripts/'setup/cmdc/setup_m5_dsa.py',
                         '--plan','--mode',mode,'--batch-size',batch,'--platform-tuning']))
    assert profile['copy_mode'] == int(mode) and profile['outer_batch'] == int(batch)
    assert profile['copy_backend'] == ('cpu' if mode in ('0', '16') else 'cxl')
cpu16 = json.loads(subprocess.check_output(['python3',scripts/'setup/cmdc/setup_cpu.py',
                                           '--plan','--mode','16','--batch-size','512']))
assert cpu16['planned_selectors']['cxl_offload_mode'] == 16
assert cpu16['planned_selectors']['offload_migrate_batch_size'] == 512
print('Experiment 9: verified all ten runnable rows, including CPU split unmap at batch 512.')
runner = scripts/'exp-10a/run.sh'
def exp10a(*args):
    output = subprocess.check_output(['bash', runner,'--single-sweep','--plan', *args], text=True)
    return list(csv.DictReader(io.StringIO(output), delimiter='\t'))
matrix = exp10a()
assert len(matrix) == 24
configs = {'ucr-1': ('0','1'), 'ucr-512': ('0','512'), 'type2-512-both-opt': ('82','512')}
keys = ('case','policy','database','workload')
for case, (mode, batch) in configs.items():
    for policy, db, wl in itertools.product(('damon','m5'), ('memcached','tarantool'), ('au','cu')):
        row, = exp10a('--case',case,'--policy',policy,'--db',db,'--workload',wl[0])
        assert row in matrix and (row['mode'],row['outer_pages']) == (mode,batch)
        assert tuple(row[k] for k in keys) == (case,policy,db,wl)
sys.path.insert(0, str(software/'cmdc/testing_scripts/test_page_mig'))
from damon_policy import preset
ctx, = preset().contexts
scheme, = ctx.schemes
assert (ctx.ops, scheme.action, scheme.target_nid, ctx.intervals.sample, ctx.intervals.aggr) == (
    'paddr', 'migrate_hot', 0, 100_000, 2_000_000)
print('Experiment 10a: verified all 24 cases and the DAMON preset.')
runner = scripts/'exp-10b/run.sh'
out = subprocess.check_output(['bash',runner,'--single-sweep','--plan'], text=True)
matrix = list(csv.DictReader(io.StringIO(out), delimiter='\t'))
fields = ('case','policy','database','workload','mode','outer_pages')
assert len(matrix) == 18
for batch, db, wl in itertools.product(('64','256','512'), ('redis','memcached','tarantool'), ('au','cu')):
    out = subprocess.check_output(['bash',runner,'--single-sweep','--plan','--batch',batch,'--db',db,'--workload',wl[0]],text=True)
    row, = csv.DictReader(io.StringIO(out), delimiter='\t')
    assert row in matrix and tuple(row[k] for k in fields) == (f'type2-{batch}-both-opt','m5',db,wl,'82',batch)
print('Experiment 10b: verified all 18 static_m5 Type2 cases.')
graph_runner = scripts/'exp-10c/run.sh'
per_page = run_path(str(graph_runner.parent/'collect.py'))['per_page']
assert per_page(7500,3) == 2.5
try:
    per_page(7500,0)
except ValueError:
    pass
else:
    raise AssertionError('Migration time needs a successful page')
out = subprocess.check_output(['bash',graph_runner,'--single-sweep','--plan'], text=True)
graph_cases = list(csv.DictReader(io.StringIO(out), delimiter='\t'))
assert len(graph_cases) == 9
for case, (mode, batch) in {'ucr-1': ('0','1'), 'ucr-512': ('0','512'), 'type2-both-opt-512': ('82','512')}.items():
    for bench, (name, trials) in {'bc': ('twitter.sg','15'), 'bfs': ('urand_u27_k15.sg','100'),
                                 'cc': ('urand_u27_k15.sg','50')}.items():
        out = subprocess.check_output(['bash',graph_runner,'--single-sweep','--plan','--case',case,'--benchmark',bench],text=True)
        row, = csv.DictReader(io.StringIO(out), delimiter='\t')
        assert row in graph_cases and (row['mode'],row['outer_pages'],row['graph'],row['trials'],row['policy']) == (
            mode,batch,name,trials,'static_m5')
        assert (row['case'], row['benchmark']) == (case,bench)
        assert (root/'assets/gapbs/graphs'/name).is_file()
print('Experiment 10c: verified all nine graph cases and migration time per page.')
gups = scripts/'exp-10d'
subprocess.run(['sha256sum','-c','--quiet','SHA256SUMS'],cwd=gups,check=True)
subprocess.run([sys.executable,'-B',software/'cmdc/gups/offline_test.py'],check=True)
matrix = list(csv.DictReader(io.StringIO(subprocess.check_output(['bash',gups/'run.sh','--plan'],text=True)),delimiter='\t'))
assert len(matrix)==6
assert {(r['case'],r['repeat']) for r in matrix} == set(itertools.product(
    ('ucr-1','ucr-512','type2-both-opt-512'),('1','2')))
for row in matrix:
    assert (row['mode'], row['batch']) == {
        'ucr-1': ('0','1'), 'ucr-512': ('0','512'), 'type2-both-opt-512': ('82','512')}[row['case']]
    assert row['stage']=='p07-r'+row['repeat']
    assert [row[k] for k in ('warmup_s','duration_s','period_s','shifts')]==['30','128','7','14']
    assert int(row['warmup_s']) + int(row['shifts'])*int(row['period_s']) == int(row['duration_s'])
print('Experiment 10d: verified six launches with 14 measured intervals each.')
for exp, sizes in [('12a', (16,32,64,128,256,512)), ('12b', (1024,))]:
    folder = scripts/('exp-' + exp)
    modes = {'local': (0,0,0), 'local-hwpf': (0,1,0), 'cxl': (1,0,0),
             'cxl-hwpf': (1,1,0), 'cxl-cmdp': (1,0,1)}
    cmd = ['bash',folder/'run.sh','--plan']
    rows = list(csv.DictReader(io.StringIO(subprocess.check_output(cmd,text=True)), delimiter='\t'))
    expected = [(k, n) for n in sizes for k in modes]
    assert [(r['case'],int(r['size_mib'])) for r in rows] == expected
    for r in rows:
        assert tuple(int(r[x]) for x in ('node','hwpf','cmdp')) == modes[r['case']]
        assert [int(r[x]) for x in ('cpu','samples','warmups','sample_ms')] == [16,5,1,500]
        assert [int(r[x]) for x in ('lines','ahead_bytes','hints_per_packet')] == (
            ([4,8192,2] if exp=='12a' else [128,65536,8]) if r['cmdp']=='1' else [0,0,0])
    assert subprocess.run(cmd+['--size-mib','77'],capture_output=True).returncode == 2
    print(f'Experiment {exp} verified all {len(rows)} cases.')
inputs = json.loads((root/'assets/cmdp/inputs.json').read_text())
files = dict(line.split('  ', 1)[::-1] for line in (root/'assets/cmdp/SHA256SUMS').read_text().splitlines())
assert len(files) == 11 and files == {v['path']:v['sha256'] for v in inputs.values()}
for exp,count in [('13a',40),('13b',9)]:
    folder = scripts/('exp-'+exp)
    plan_text = subprocess.check_output(['bash',folder/'run.sh','--plan'],text=True)
    rows = list(csv.DictReader(io.StringIO(plan_text),delimiter='\t'))
    if exp == '13a':
        datasets = [(f'd{d}-m{m}', d, m) for d,m in itertools.product((128,256),(16,32,48,64))]
        modes = ('none','hwpf','swpf','hw+sw','cmd-p')
    else:
        datasets = [(name,64,0) for name in ('books','clothing','kitchen')]
        modes = ('none','hwpf','cmd-p')
    assert len(rows)==count
    assert [(r['dataset'],int(r['dimension']),int(r['m']),r['case']) for r in rows] == [
        (*dataset, mode) for dataset,mode in itertools.product(datasets, modes)]
    for cfg in rows:
        meta = inputs[cfg['dataset']]
        assert len(bytes.fromhex(meta['answers_sha256']))==32 and int(cfg['queries'])==meta['queries']
        assert cfg['samples']==cfg['threads']=='1'
        assert (int(cfg['expected_packets']) > 0) == (cfg['cmdp']=='1') == (cfg['case']=='cmd-p')
    print(f'Experiment {exp} verified all {count} cases.')
rows = list(csv.DictReader(io.StringIO(subprocess.check_output(
    [sys.executable, scripts/'run_cmdp.py', '1', '--experiment', 'exp-14', '--plan'],
    text=True)), delimiter='\t'))
assert [r['experiment'] for r in rows] == ['exp-14a'] * 27 + ['exp-14b'] * 27
assert all(r['samples'] == '1' for r in rows)
assert len({(r['dataset'],r['threads'],r['case']) for r in rows})==54
for r in rows:
    assert int(r['queries']) == inputs[r['dataset']]['queries']
    assert r['worker_cpus'] in ('0','0,1','0,1,2,3') and r['node']=='1' and r['membind']=='0'
    assert int(r['expected_packets']) > 0 if r['cmdp']=='1' else int(r['expected_packets']) == 0
print('Figure 14 launcher verified 27 cases per panel and one pass per case.')
for panel,app,keys,modes in [
        ('14a','hnsw',('d128-m32','d128-m48','d128-m64'),('none','hw+sw','cmd-p')),
        ('14b','merci',('books','clothing','kitchen'),('none','hwpf','cmd-p'))]:
    folder = scripts/('exp-'+panel)
    cmd = ['bash',folder/'run.sh','--plan']
    plan14 = list(csv.DictReader(io.StringIO(subprocess.check_output(cmd,text=True)),delimiter='\t'))
    expected = list(itertools.product(keys,('1','2','4'),modes))
    assert [(r['dataset'],r['threads'],r['case']) for r in plan14] == expected
    combined = [r for r in rows if r['experiment']=='exp-'+panel]
    for row, launched in zip(plan14, combined):
        assert all(launched[k] == v for k,v in row.items() if k != 'experiment')
        assert row['experiment']==panel and row['app']==app and row['samples']=='1'
        if row['cmdp']=='1':
            if panel=='14a':
                assert row['policy']==('n16-p3' if row['threads']=='4' else 'full')
            else:
                assert row['hint_format']=='fid1'
    print(f'Experiment {panel} verified all 27 cases.')
scaling = json.loads(subprocess.check_output(['bash',scripts/'setup/cmdp-system.sh','--cxl-only','--plan'],text=True))
assert scaling['modules']=={'buff_test':[1,8<<30]} and scaling['cpu_khz']==2000000
cmdp = json.loads(subprocess.check_output(['bash',scripts/'setup/cmdp-system.sh','--plan'], text=True))
assert cmdp['cpu_khz']==2000000 and cmdp['cxl_buffer_node']==1 and not cmdp['starts_workload']
assert cmdp['modules']=={'cmdp_local':[0,1<<30], 'buff_test':[1,8<<30]}
subprocess.run([sys.executable,'-B','-m','unittest','discover','-s',software/'cmdp/tests'],check=True)
print('Integrity checks passed for the migration and CMD-P experiment plans.')
PY
python3 -B "$ae/software/tests/test_layout.py"
python3 -B "$ae/software/tests/test_run_cmdc.py"
python3 -B "$ae/software/tests/test_run_cmdp.py"
python3 -B "$ae/software/tests/test_run_cmdp_llvm.py"
