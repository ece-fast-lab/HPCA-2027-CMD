#!/usr/bin/env python3
"""Offline tests for CMD-P plans, raw validation, publication and recovery."""
from collections import Counter
from contextlib import redirect_stdout, redirect_stderr
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import run_cmdp as r
import cmdp_results as results
import runner
import validate
import scaling
sys.path.insert(0, str(r.AE / 'software/cmdp/tests'))
from test_cmdp import fixture


def parse(*args):
    with patch.object(sys, 'argv', ['run_cmdp.py', *args]):
        return r.options()


def planned(*args):
    opts, extra = parse(*args)
    assert not opts.run
    return list(csv.DictReader(io.StringIO(r.build(opts, extra)[1]), delimiter='\t'))


class Plans(unittest.TestCase):
    def test_default_and_groups(self):
        rows = planned()
        self.assertEqual(Counter(x['experiment'] for x in rows), dict(zip(r.FIGURES, (30, 5, 40, 9, 27, 27))))
        self.assertEqual(sum(int(x['samples']) for x in rows), 278)
        for group, panels in r.GROUPS.items():
            selected = planned('2', '--experiment', group, '--plan')
            subset = [x for x in rows if x['experiment'] in panels]
            self.assertEqual([x['case'] for x in selected], [x['case'] for x in subset] * 2)
            self.assertEqual([x['iteration'] for x in selected], ['1']*len(subset) + ['2']*len(subset))
        for x in rows:
            if x['cmdp'] == '1' and x['experiment'] in ('exp-13b','exp-14b'):
                self.assertEqual((x['samples'], x['hint_format']), ('1','fid1'))
            if x['cmdp'] == '1' and x['experiment'] == 'exp-14a':
                self.assertEqual(x['policy'], 'n16-p3' if x['threads'] == '4' else 'full')

    def test_filters(self):
        self.assertEqual(len(planned('--experiment','exp-12a','--size-mib','16')), 5)
        self.assertEqual(len(planned('--experiment','exp-13a','--dim','256','--m','32')), 5)
        self.assertEqual(len(planned('--experiment','exp-14b','--pilot')), 9)
        self.assertEqual(len(planned('--experiment','exp-14a','--m','48','--threads','4','--case','cmd-p')), 2)
        self.assertEqual(len(planned('--experiment','exp-14b','--dataset','books','--merci-format','both')), 12)

    def test_platform_guard(self):
        opts, extra = parse('--experiment', 'exp-12')
        jobs, _ = r.build(opts, extra)
        with patch.object(r.hw, 'check_host'), patch.object(r.setup, 'parameters', return_value=None), \
                patch.object(r.setup, 'topology', side_effect=r.hw.SetupError('wrong topology')) as check:
            self.assertRaises(r.hw.SetupError, r.preflight, jobs)
            check.assert_called_once_with(cxl_only=False)
            check.side_effect = None
            self.assertEqual(r.preflight(jobs)['commit'], scaling.FID1)
        with patch.dict(os.environ, CMD_AE_RESULTS=str(SCRIPTS)):
            self.assertRaises(r.hw.SetupError, r.setup.sweep_dir, '12a')

    def test_filtered_publication(self):
        flags = ['run_cmdp.py','--run','--experiment','exp-12a','--size-mib','16']
        with patch.object(sys, 'argv', flags), patch.object(r.os, 'geteuid', return_value=0), \
                patch.object(r, 'locks') as lock, patch.object(r, 'execute', return_value=0) as run, \
                patch.object(r, 'notify') as ping:
            self.assertEqual(r.main(), 0)
            lock.assert_called_once_with(r.CAMPAIGN_LOCK)
            self.assertFalse(run.call_args.kwargs['publish'])
            ping.assert_not_called()

    def test_arguments(self):
        self.assertTrue(parse('1')[0].shortcut)
        self.assertFalse(parse('--iterations','2')[0].run)
        self.assertFalse(parse('2','--plan')[0].run)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'nested/result-rev-b'
            self.assertEqual(planned('1','--plan','--output-dir',str(target)), planned())
            self.assertFalse(target.exists())
        with redirect_stderr(io.StringIO()):
            for args in ('0', '100', '1 --iterations 2', '--case hwpf', '--experiment exp-14 --threads 4',
                         '--plan --run', '--resume-campaign nowhere', '--output-dir',
                         '--experiment exp-13a --collect here', '--experiment exp-13b --ru',
                         '--replay here', '--experiment exp-13a --replay here --m 32',
                         '1 --experiment exp-12a --replay here'):
                with self.assertRaises(SystemExit):
                    parse(*args.split())

    def test_shortcut_and_alerts(self):
        with patch.object(sys, 'argv', ['run_cmdp.py','1']), patch.object(r.os,'geteuid',return_value=1000), \
                patch.object(r.os,'execvp',side_effect=SystemExit) as sudo, patch.object(r,'notify') as ping:
            self.assertRaises(SystemExit, r.main)
            self.assertEqual(sudo.call_args.args[0], 'sudo')
            ping.assert_not_called()
        with patch.object(r.os, 'geteuid', return_value=0), patch.object(r, 'notify') as ping, \
                patch.object(r, 'locks', side_effect=RuntimeError('busy')) as locks:
            for flags in ([], ['--no-pushover']):
                with patch.object(sys, 'argv', ['run_cmdp.py','--experiment','exp-12b','--run', *flags]), \
                        redirect_stderr(io.StringIO()):
                    self.assertRaises(RuntimeError, r.main)
            locks.assert_called_with(r.CAMPAIGN_LOCK)
            self.assertEqual(ping.call_count, 1)
            self.assertEqual(ping.call_args.kwargs['project'], 'CMD-P')

    def test_reference_plots(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            for panel in ('13a', '13b', '14a', '14b'):
                # Build a temporary one-pass table without shipping any prior measurements.
                assets = Path(folder)
                path = assets / 'reference' / ('exp-' + panel) / 'reference_latency.csv'
                path.parent.mkdir(parents=True)
                data = list(r.app_validate.matrix(panel))
                for row in data:
                    seconds = 2 if row['case'] == 'none' else 1
                    row.update(verified='PASS', accepted_packets=row['expected_packets'],
                               answers_sha256=r.app_validate.INPUTS[row['dataset']]['answers_sha256'],
                               seconds=seconds, us_per_query=1e6 * seconds / row['queries'],
                               speedup_vs_none=2 / seconds)
                with path.open('w', newline='') as stream:
                    writer = csv.DictWriter(stream, fieldnames=data[0].keys())
                    writer.writeheader()
                    writer.writerows(data)
                (assets / 'SHA256SUMS').write_text(f'{r.sha(path)}  ./{path.relative_to(assets)}\n')
                refs = r.app_validate.reference(panel, assets)
                path.write_text('invalid')
                with self.assertRaisesRegex(r.hw.SetupError, 'checksum mismatch'):
                    r.app_validate.reference(panel, assets)
                matrix = r.matrix('exp-' + panel)
                points = results.aggregate(panel, [refs], matrix[0].keys())
                for row, ref in zip(points, refs):
                    self.assertAlmostEqual(row['speedup_vs_none'], ref['speedup_vs_none'])
                out = Path(folder) / (panel + '.png')
                results.draw(panel, points, out)
                self.assertEqual(out.read_bytes()[:4], b'\x89PNG')

    def test_ratio_of_means(self):
        runs = [[dict(dataset='books', threads=1, case=case, seconds=t, queries=100)
                 for case, t in zip(('none','cmd-p'), pair)] for pair in [(4,1), (8,5)]]
        points = results.aggregate('14b', runs, ('dataset','threads','case','queries'))
        self.assertEqual(points[1]['speedup_vs_none'], 2.0)

    def test_fid1_va_mode(self):
        self.assertEqual(runner.programming(r.RECEIPT)['commit'], scaling.FID1)
        row, events, info, trace = fixture()
        info['commit'] = scaling.FID1
        for snap in (info['before'], info['after'], *trace):
            snap.update({'105':scaling.SIGNATURE, '106':17, '107':4})
        validate.counters(row, events, info, trace)
        for snap, reg in ((trace[6], '105'), (trace[6], '106'), (info['after'], '107'),
                          (info['after'], '104'), (info['after'], '96')):
            snap[reg] += 1
            self.assertRaises(r.hw.SetupError, validate.counters, row, events, info, trace)
            snap[reg] -= 1


def write_json(path, obj):
    path.write_text(json.dumps(obj) + '\n')


def fake_stream_sweep(sweep, cfg, tag):
    """Exercise the real collector and planner without a device or workload."""
    receipt = runner.programming(r.RECEIPT)
    common = dict(boot=cfg['boot'], commit=cfg['commit'], binary='ab'*32)
    buffers = dict(source_pa=0x8200000000, hint_pa=0x8900000000, local_pa=0x100000000,
                   cxl={'node':1}, local={'node':0})
    meta = dict(**common, experiment='12b', host='janux-spr4', kernel=cfg['kernel'], status='PASS',
                programming=receipt, scripts_sha256=cfg['manifests']['scripts'], software_sha256=cfg['manifests']['software'], start=tag, case=None, mib=None)
    write_json(sweep/'run.json', meta)
    (sweep/'setup').mkdir()
    write_json(sweep/'setup/report.json', dict(status='PASS', boot_id=cfg['boot'], selector=1,
               placement=buffers, checks={'offline':True}))
    write_json(sweep/'postflight.json', dict(boot_id=cfg['boot'], host=meta['host'], kernel=cfg['kernel'],
               source_pa=buffers['source_pa'], hint_pa=buffers['hint_pa'], csr={'95':r.setup.IDLE}))
    clock = dict(online_cpus=list(range(32)), boost='0', policies={'policy0':dict(
        affected_cpus=' '.join(map(str,range(32))), scaling_governor='userspace',
        scaling_min_freq='2000000', scaling_max_freq='2000000', scaling_setspeed='2000000')})
    rows = list(validate.matrix('12b'))
    (sweep/'matrix.tsv').write_text(r.table(rows))
    (sweep/'completed.tsv').write_text(r.table([dict(case_size=validate.label(x), seconds=3) for x in rows]))
    for row in rows:
        _, events, info, trace = fixture('12b', row['case'])
        events[0]['pa'] = buffers['source_pa' if row['node'] else 'local_pa']
        msrs = {i:0 if row['hwpf'] else r.hw.HWPF_MASK for i in range(32)}
        info.update(**common, row=row, rc=0, buffers=buffers, end_boot=cfg['boot'],
                    clock_before=clock, clock_after=clock, prefetch_before=msrs, prefetch_after=msrs)
        for snap in (info['before'], info['after']):
            snap.update({'10':buffers['source_pa'], '16':8<<30, '64':buffers['hint_pa']+4096})
        for snap in (info['before'], info['after'], *trace):
            snap.update({'105':scaling.SIGNATURE, '106':0, '107':0})
        folder = sweep/'raw'/validate.label(row)
        folder.mkdir(parents=True)
        write_json(folder/'counters.json', info)
        (folder/'bench.jsonl').write_text(''.join(json.dumps(ev)+'\n' for ev in events))
        (folder/'progress.tsv').write_text(r.table(trace))
    validate.collect(sweep, '12b')


class Campaign(unittest.TestCase):
    def test_campaign(self):
        opts, extra = parse('2', '--experiment','exp-12b')
        jobs, plan = r.build(opts, extra)
        cfg = dict(boot='fixture', kernel=r.setup.CURRENT_KERNEL, commit=scaling.FID1,
                   manifests={d:r.sha(r.AE/d/'SHA256SUMS') for d in ('scripts','software','assets')}, receipt_sha256=r.sha(r.RECEIPT))
        ping = Mock(return_value='offline')
        measure = r.measure
        captures = []

        def worker(cmd, **kwargs):
            self.assertEqual(cmd, jobs[0][2])
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            base = Path(kwargs['env']['CMD_AE_RESULTS'])
            self.assertEqual(Path(kwargs['env']['CMD_AE_OUTPUT_DIR']), selected)
            with patch.dict(os.environ, kwargs['env']):
                sweep = r.setup.sweep_dir('12b')
            self.assertEqual(sweep.parent, base / 'exp-12b')
            fake_stream_sweep(sweep, cfg, base.name)
            captures.append(sweep)
            if len(captures) == 1:
                (base.parent/'STOP').touch()

        def launch(group, cmd, log):
            with patch.object(subprocess, 'run', side_effect=worker):
                return measure(group, cmd, log)

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(r, 'RESULTS', Path(tmp)/'results'), patch.object(r.setup, 'AE', Path(tmp)), \
                patch.object(r, 'preflight', return_value=cfg), patch.object(r, 'measure', side_effect=launch), \
                patch.object(r.hw, 'configuration_checks', return_value={'offline':True}), \
                patch.object(r.setup, 'BOOT', Path(tmp)/'boot'):
            selected = Path(tmp)/'nested/result-rev-b'
            opts, _ = parse('2','--experiment','exp-12b','--output-dir',str(selected))
            r.setup.BOOT.write_text('fixture\n')
            self.assertEqual(r.execute(opts, jobs, plan, ping), 75)
            self.assertFalse(r.RESULTS.exists())
            root, = selected.glob('cmdp-rerun-*')
            self.assertEqual((root/'exit_status').read_text(), '75\n')
            self.assertFalse((selected/'exp-12b-data').exists())
            opts.resume_campaign = root
            with patch.object(opts,'output_dir',Path(tmp)/'wrong'), self.assertRaisesRegex(ValueError, 'output-dir'):
                r.execute(opts, jobs, plan, ping)
            (root/'STOP').rename(root/'paused')
            with self.assertRaisesRegex(ValueError, 'changed'):
                r.execute(opts, jobs, plan+'x', ping)
            with patch.dict(cfg, boot='other-boot'), self.assertRaisesRegex(ValueError, 'changed'):
                r.execute(opts, jobs, plan, ping)
            with patch.object(r, 'measure', side_effect=RuntimeError('offline failure')):
                self.assertRaises(RuntimeError, r.execute, opts, jobs, plan, ping)
            self.assertEqual((root/'exit_status').read_text(), '1\n')
            self.assertEqual(r.execute(opts, jobs, plan, ping), 0)
            self.assertEqual(len(captures), 2)
            self.assertEqual((root/'exit_status').read_text(), '0\n')
            self.assertEqual(len(results.read(root/'combined/exp-12b/throughput.csv')), 10)
            data = selected/'exp-12b-data'
            version = (data/'latest').resolve(strict=True)
            self.assertEqual(len(results.read(data/'plot-values.csv')), 5)
            self.assertEqual(len(results.read(data/'samples.csv')), 50)
            self.assertEqual((version/'iteration-1/raw').resolve(), captures[0])
            self.assertEqual((selected/'exp-12b-result.png').resolve(), version/'result.png')
            subprocess.run(['sha256sum','--quiet','-c','SHA256SUMS'], cwd=version, check=True)
            self.assertIn('Paused', [call.args[0] for call in ping.call_args_list])
            self.assertEqual(ping.call_args.args[0], 'Complete')
            with self.assertRaises(ValueError):
                r.publish_panel('exp-12b', [captures[0]]*2, selected, 'replay')
            before = results.digests(captures[0])
            r.publish_panel('exp-12b', captures[:1], selected, 'replay')
            self.assertEqual(before, results.digests(captures[0]))
            latest = (data/'latest').resolve()
            self.assertNotEqual(latest, version)
            self.assertTrue(version.is_dir())
            self.assertEqual(json.loads((latest/'source.json').read_text())['origin'], 'replay')
            (captures[0]/'samples.csv').write_text('damaged\n')
            self.assertRaises(ValueError, r.execute, opts, jobs, plan, ping)
            self.assertRaises(ValueError, r.publish_panel, 'exp-12b', captures, selected, 'replay')
            self.assertEqual((data/'latest').resolve(), latest)
            self.assertEqual((captures[0]/'samples.csv').read_text(), 'damaged\n')


if __name__ == '__main__':
    unittest.main()
