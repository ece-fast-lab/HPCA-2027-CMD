#!/usr/bin/env python3
"""Offline regression tests for the CMD-C controller. Never invoke a live runner."""
import csv
from collections import Counter
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent/'software/cmdc/testing_scripts/test_page_mig')]
import run_cmdc as r
import cmdc_notify
import manager_profile as mp
from type2_options import record_options


def read_plan(*args):
    raw = subprocess.check_output([sys.executable, '-B', SCRIPTS/'run_cmdc.py', '--plan', *args], text=True)
    return list(csv.DictReader(io.StringIO(raw), delimiter='\t'))


def plans():
    rows = read_plan()
    counts = {'exp-9':10, 'exp-10a':24, 'exp-10b':18, 'exp-10c':9, 'exp-10d':6, 'exp-11':36}
    assert len(rows) == 103 and Counter(row['experiment'] for row in rows) == counts
    assert all(row['iteration']=='1' for row in rows)
    assert all(row['type2_mask'] == ('3' if row['mode']=='82' else '0') for row in rows)
    assert Counter(row['mode'] for row in rows) == {'0':30, '4':18, '16':2, '66':2, '82':51}
    assert read_plan('--snc2') == rows
    assert len(read_plan('--figures-only')) == 97
    assert list(dict.fromkeys(row['experiment'] for row in rows)) == list(counts)
    for row in rows:
        if row['experiment'] in ('exp-11','exp-10d'):
            assert [row[k] for k in ('manager_core','manager_cpu_node','manager_memory_node',
                                     'manager_policy','tracker_period')] == ['31','1','1','fixed','256' if row['experiment']=='exp-10d' else '32']
        else:
            assert not row['manager_policy']
    assert mp.memory_policy(2) == '--membind=1'
    assert mp.memory_policy(1) == '--membind=0'
    assert mp.memory_policy(1, True) == '--preferred=0'
    try:
        mp.memory_policy(2, True)
    except ValueError:
        pass
    else:
        raise AssertionError('SNC-2 accepted a non-strict manager policy')
    base = '-a 1024 -s 10 -l 5 -R 32'.split()
    for selection, args in [('adaptive', base), ('fixed', [*base, '-A'])]:
        with mock.patch.dict(os.environ, CMD_AE_MANAGER_POLICY=selection), mock.patch.object(Path, 'is_dir', return_value=True):
            assert mp.db_command() == ['numactl','-C','31','--membind=1',str(mp.MANAGER),*args]
            assert mp.db_args(selection, True) == [*args, '-m']
    for exp, count in counts.items():
        cmd = ['bash', SCRIPTS/exp/'run.sh', '--plan']
        native = list(csv.DictReader(io.StringIO(subprocess.check_output(cmd, text=True)), delimiter='\t'))
        assert len(native) == count
        if exp=='exp-10d':
            assert all(row['period_s']=='7' for row in native)
            continue
        assert all(row['iteration']=='1' and row['experiment']==exp for row in native)
        assert all(row['type2_mask'] == ('3' if row['mode']=='82' else '0') for row in native)
    gups = read_plan('--experiment','exp-10d')
    assert len(gups)==6 and all(r['period_s']=='7' and r['duration_s']=='128' and r['topology']=='snc2' for r in gups)
    assert all(all(row[k]==v for k,v in r.items()) for r,row in
               zip(gups,(row for row in rows if row['experiment']=='exp-10d'), strict=True))
    legacy = read_plan('--experiment','exp-10d','--snc-off')
    assert len(legacy)==6 and all(r['period_s']=='11' and r['topology']=='snc-off' for r in legacy)
    assert Counter((r['case'],r['repeat']) for r in gups)==Counter(
        (case,rep) for case in ('ucr-1','ucr-512','type2-both-opt-512') for rep in ('1','2'))
    def shortcut_plan(*args):
        out = subprocess.check_output([sys.executable, '-B', SCRIPTS/'run_cmdc.py', *args, '--plan'], text=True)
        return list(csv.DictReader(io.StringIO(out), delimiter='\t'))
    assert shortcut_plan('1')==rows
    with tempfile.TemporaryDirectory() as tmp:
        out=Path(tmp)/'nested/result-rev-a'
        assert shortcut_plan('1','--output-dir',os.path.relpath(out))==rows
        assert not out.exists()
    assert shortcut_plan('2')==rows + [dict(row, iteration='2') for row in rows]
    assert shortcut_plan('1','--experiment','exp-10d')==gups
    for seconds,total in (('7','128'),('8','142')):
        short=shortcut_plan('1','--experiment','exp-10d','--snc2','--period-s',seconds)
        assert len(short)==6 and all((r['period_s'],r['duration_s'],r['shifts'])==(seconds,total,'14') for r in short)
        assert [(r['case'],r['repeat']) for r in short]==[(r['case'],r['repeat']) for r in gups]
    doubled=shortcut_plan('2','--experiment','exp-10d','--snc2')
    assert len(doubled)==12 and {row['topology'] for row in doubled}=={'snc2'}
    assert Counter(row['iteration'] for row in doubled)=={'1':6,'2':6}
    again = read_plan('--iterations','2')
    assert len(again)==206 and Counter(row['iteration'] for row in again)=={'1':103,'2':103}
    subset = read_plan('--type2-mask','0')
    assert len(subset)==97 and all(row['type2_mask']=='0' for row in subset)
    one, = read_plan('--experiment','exp-11','--backend','ucr-dsa','--batch','64','--db','redis','--workload','a')
    assert one['mode']=='4' and one['workload']=='au' and one['type2_mask']=='0'
    one, = read_plan('--experiment','exp-10a','--case','type2-512-both-opt',
                     '--policy','m5','--db','tarantool','--workload','c')
    assert one['mode']=='82' and one['type2_mask']=='3' and one['iteration']=='1'
    for args in (['--period-s','8'],['--experiment','exp-10d','--period-s','6'],['--experiment','exp-10d','--type2-mask','0'],['--snc-off'], ['--include-type2-ab'],
                 ['--experiment','exp-10a-type2-ab'], ['--output-dir'], ['--replay','/tmp'],
                 ['--generic-spr4'], ['--experiment','exp-12a'], ['--experiment','exp-12b'],
                 ['--experiment','exp-13a'], ['--experiment','exp-13b'], ['--iterations','0'],
                 ['--iterations','100'], ['--plan','--run'], ['--type2-mask','1']):
        assert subprocess.run([sys.executable,'-B',SCRIPTS/'run_cmdc.py','--plan',*args], capture_output=True).returncode != 0


def gups_launcher(root):
    for topology, suffix in (([], '-snc2-7s'), (['--snc-off'], ''), (['--snc2','--period-s','11'], '-snc2'),
                             (['--snc2','--period-s','7'], '-snc2-7s'),
                             (['--snc2','--period-s','8'], '-snc2-8s')):
        runs = []
        args=['run_cmdc.py','2','--experiment','exp-10d',*topology,'--shared-reset-confirmed','--no-pushover']
        args += ['--output-dir',os.path.relpath(root)]
        def fake(cmd, cwd, check, env):
            assert Path(env['CMD_AE_OUTPUT_DIR']) == root == Path(env['CMD_AE_RESULTS'])
            assert cwd == r.AE and check
            assert cmd[:2] == ['bash', SCRIPTS/'exp-10d/run.sh']
            assert ('--snc2' in cmd)==('--snc-off' not in topology)
            if '--period-s' in topology:
                assert cmd[cmd.index('--period-s')+1]==topology[-1]
            assert ('--shared-reset-confirmed' in cmd)==(not runs)
            path = root/('exp-10d'+suffix)/f'cgroup-reset-test-{len(topology)}-{len(runs)}'
            path.mkdir()
            Path(cmd[cmd.index('--campaign-record')+1]).write_text(str(path)+'\n')
            runs.append(path)
        with mock.patch.object(sys,'argv',args), mock.patch.object(r,'RESULTS',root/'unused'), \
             mock.patch.object(r.os,'geteuid',return_value=0), mock.patch.object(r,'locks') as guard, \
             mock.patch.object(r.subprocess,'run',side_effect=fake), mock.patch.object(r,'notify') as ping, \
             mock.patch.object(r,'publish') as export, redirect_stdout(io.StringIO()):
            assert r.main()==0 and len(runs)==2
            export.assert_called_once_with('exp-10d',runs,root,'measured','--snc-off' not in topology)
            guard.assert_not_called()
            ping.assert_not_called()
        with mock.patch.object(sys,'argv',args), mock.patch.object(r,'RESULTS',root/'unused'), \
             mock.patch.object(r.os,'geteuid',return_value=0), mock.patch.object(r,'publish') as export, \
             mock.patch.object(r.subprocess,'run',side_effect=subprocess.CalledProcessError(1,'stopped')), \
             redirect_stdout(io.StringIO()):
            try:
                r.main()
            except subprocess.CalledProcessError:
                pass
            else:
                raise AssertionError('expected GUPS stop')
            export.assert_not_called()


def metrics():
    from cmdc_results import reduce_runs
    first = dict(case='one',iteration=1,completed_waits='0',mean_wait_us='')
    second = dict(first,iteration=2,completed_waits='12',mean_wait_us='6')
    def reduce(rows,field):
        return reduce_runs(rows, ('case',), field, 2)[('one',)]
    assert reduce([first,second],'completed_waits') == 6
    assert reduce([first,second],'mean_wait_us') == 6
    assert reduce([first,dict(first,iteration=2)],'mean_wait_us') is None
    for invalid in ([first], [first,first], [first,dict(second,mean_wait_us='nan')]):
        try:
            reduce(invalid,'mean_wait_us')
        except ValueError:
            pass
        else:
            raise AssertionError('invalid iteration data accepted')


def replay_profiles(root):
    from cmdc_results import gups_profile
    captures = []
    for i, (cfg, expected) in enumerate([
            ({'cxl_node':2,'period_s':7}, ('exp-10d', True, 7)),
            ({'cxl_node':2,'period_s':8}, ('exp-10d-snc2-8s', True, 8)),
            ({'cxl_node':2}, ('exp-10d-snc2', True, 11)),
            ({}, ('exp-10d-snc-off', False, 11))]):
        folder=root/f'fixture-{i}'
        folder.mkdir()
        (folder/'config.json').write_text(json.dumps(cfg))
        captures.append(folder)
        assert gups_profile([folder]) == expected
    for paths,snc2 in [(captures[:2],None), (captures[2:],None), (captures[:1],False)]:
        try:
            gups_profile(paths, snc2)
        except ValueError:
            pass
        else:
            raise AssertionError('mixed GUPS profiles accepted')


def launch_checks():
    with mock.patch.object(sys,'argv',['run_cmdc.py','1']), mock.patch.object(r,'locks') as guard, \
         mock.patch.object(r.os,'geteuid',return_value=1234), \
         mock.patch.object(r.os,'execvp',side_effect=SystemExit) as sudo:
        try:
            r.main()
        except SystemExit:
            pass
        sudo.assert_called_once_with('sudo',['sudo','--','python3','-u','-B',str(SCRIPTS/'run_cmdc.py'),'1'])
        guard.assert_not_called()
    # A non-root attempt must never create a lock in /run/lock.
    with mock.patch.object(sys, 'argv', ['run_cmdc.py','--run']), \
         mock.patch.object(r.os,'geteuid',return_value=1234), \
         mock.patch.object(r,'locks') as locks, mock.patch.object(r,'notify') as ping:
        try:
            r.main()
        except ValueError as exc:
            assert 'sudo' in str(exc)
        else:
            raise AssertionError('accepted unprivileged --run')
        locks.assert_not_called()
        ping.assert_not_called()
    with mock.patch.object(cmdc_notify, 'credentials', return_value=('fake', 'sample')), \
         mock.patch.object(cmdc_notify, 'send', side_effect=TimeoutError('private')):
        assert cmdc_notify.notify('test','offline') == 'unavailable (TimeoutError)'
    with mock.patch.object(cmdc_notify, 'credentials', return_value=None):
        assert cmdc_notify.notify('test','offline') == 'not configured'


def counters(root):
    selector, stats = root/'type2_migrate_opts', root/'type2_migrate_stats'
    with mock.patch.dict(os.environ, CMD_AE_TYPE2_MASK='3'):
        for mode in (0,4,16,66,82):
            selector.write_text('3' if mode == 82 else '0')
            stats.write_text('deferred_pages 1234\nlight_batches 56\n')
            record_options(root,'before',mode,root)
            if mode == 82:
                stats.write_text('deferred_pages 1746\nlight_batches 57\n')
            record_options(root,'after',mode,root)
            assert json.loads((root/'type2_after.json').read_text())['valid']
        stats.write_text('deferred_pages 1234\nlight_batches 56\n')
        try:
            record_options(root,'after',82,root)
        except RuntimeError:
            pass
        else:
            raise AssertionError('accepted missing A+B counter activity')


def recovery(root):
    # A mock replaces every subprocess and all control access for this exercise.
    selected = root/'nested/result-rev-a'
    with mock.patch.object(sys,'argv',['run_cmdc.py','--experiment','exp-10c','--benchmark','cc','--iterations','2',
                                       '--output-dir',os.path.relpath(selected)]):
        opts, extra = r.options()
    jobs, matrix = r.build(opts, extra)
    calls = []
    ping = mock.Mock(return_value="accepted")
    def fake_request(cmd, **kwargs):
        if '--run' not in cmd:
            return
        base = Path(kwargs['env']['CMD_AE_RESULTS'])
        assert base.parent.parent == Path(kwargs['env']['CMD_AE_OUTPUT_DIR']) == selected
        calls.append(base.name)
        folder = base/'exp-10c'/f'sweep-{len(calls)}'
        folder.mkdir()
        if len(calls)==2:
            raise subprocess.CalledProcessError(11,cmd)
        rows = jobs[0][3]
        (folder/'matrix.tsv').write_text(r.table(rows))
        (folder/'migration_per_page.csv').write_text(r.table([
            dict(case=row['case'],benchmark=row['benchmark'],migration_call_us_per_page='1.5')
            for row in rows], ','))
    with mock.patch.object(r,'RESULTS',root/'results'), mock.patch.object(r,'RELEASE',os.uname().release), \
         mock.patch.object(r,'SELECTOR',root/'type2_migrate_opts'), mock.patch.object(r,'mask_state',return_value='0'), \
         mock.patch.object(r.os,'geteuid',return_value=0), mock.patch.object(r.subprocess,'run',side_effect=fake_request), \
         redirect_stdout(io.StringIO()):
        try:
            r.execute(opts, jobs, matrix, ping)
        except subprocess.CalledProcessError:
            pass
        else:
            raise AssertionError('expected failure')
        assert [c.args[0] for c in ping.call_args_list]==['Started','Figure complete','Stopped']
        assert not r.RESULTS.exists()
        opts.resume_campaign, = selected.glob('rerun-*')
        with mock.patch.object(opts,'output_dir',root/'wrong'):
            try:
                r.execute(opts,jobs,matrix,ping)
            except ValueError as error:
                assert '--output-dir' in str(error)
            else:
                raise AssertionError('resumed into the wrong output root')
        dest = opts.resume_campaign
        assert (dest/'exit_status').read_text().strip()=='1'
        (dest/'STOP').touch()
        assert r.execute(opts,jobs,matrix,ping) == 75 and len(calls) == 2
        assert ping.call_args.args[0]=='Paused'
        (dest/'STOP').unlink()
        export = mock.Mock()
        assert r.execute(opts,jobs,matrix,ping,publish=export) == 0
        export.assert_called_once_with('exp-10c',[dest/'iteration-1/exp-10c/sweep-1',
                                                dest/'iteration-2/exp-10c/sweep-3'],selected,'measured')
        assert [c.args[0] for c in ping.call_args_list[-2:]]==['Resuming','Complete']
        assert calls == ['iteration-1','iteration-2','iteration-2']
        assert (dest/'iteration-2/exp-10c/sweep-2').is_dir()
        with (dest/'combined/exp-10c/migration_per_page.csv').open() as f:
            assert Counter(row['iteration'] for row in csv.DictReader(f)) == {'1':3,'2':3}
        assert r.execute(opts,jobs,matrix,ping) == 0 and len(calls)==3
        (dest/'iteration-1/exp-10c/sweep-1/migration_per_page.csv').write_text('bad')
        try:
            r.execute(opts,jobs,matrix,ping)
        except ValueError as error:
            assert 'changed' in str(error)
        else:
            raise AssertionError('accepted modified summary')


if __name__ == '__main__':
    launch_checks()
    plans()
    metrics()
    with tempfile.TemporaryDirectory() as tmp:
        replay_profiles(Path(tmp))
        gups_launcher(Path(tmp))
        counters(Path(tmp))
        recovery(Path(tmp))
    print('Passed one-pass CMD-C planning (103 SNC-2 runs including two GUPS passes), SNC-2 placement variant, publication, averaging, multiple iterations, filters, exclusions, mask checks, lock ordering, notifications, stop, failure, resume and tamper checks.')
