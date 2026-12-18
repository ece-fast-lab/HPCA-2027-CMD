"""Figure 14 offline checks including corrupt logs and cold translation counts."""
import copy
import csv
import io
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cmdp_host as hw
import scaling as sc
from setup import AE, IDLE
from app_validate import BUILD_A, INPUTS, counters, label, matrix


class ScalingTests(unittest.TestCase):
    def plan(self, *opts, invalid=False, exp='14'):
        # Exercise the archived combined format through the shared runner.
        # The two reviewer panels still go through their packaged entry points.
        if exp == '14':
            cmd = [sys.executable, '-B', AE/'software/cmdp/app_runner.py', exp]
        else:
            cmd = ['bash', AE/f'scripts/exp-{exp}/run.sh']
        p = subprocess.run([*cmd, '--plan', *opts], text=True, capture_output=True)
        self.assertEqual(p.returncode, 2 if invalid else 0, p.stderr)
        return list(csv.DictReader(io.StringIO(p.stdout), delimiter='\t'))

    def test_separate_panels(self):
        for exp, app, pilot in [('14a','hnsw','d128-m32'), ('14b','merci','kitchen')]:
            rows = self.plan(exp=exp)
            self.assertEqual(len(rows), 27)
            self.assertEqual(len(set(map(label, matrix(exp)))), 27)
            self.assertEqual({r['app'] for r in rows}, {app})
            self.assertEqual({r['experiment'] for r in rows}, {exp})
            self.assertEqual({r['samples'] for r in rows}, {'1'})
            self.assertEqual(self.plan('--pilot', exp=exp), [r for r in rows if r['dataset']==pilot])
            for row, cfg in zip(rows, matrix(exp)):
                self.assertEqual(int(row['expected_packets']), sc.expected_packets(cfg))
            self.assertEqual(self.plan('--case','cmd-p','--threads','2','4',exp=exp),
                             [r for r in rows if r['case'] in ('none','cmd-p') and r['threads']!='1'])

    def test_14a_selection(self):
        rows = list(matrix('14a'))
        totals = {32:4450220, 48:4592096, 64:4537840}
        for row, full in zip(rows, matrix('14',app='hnsw')):
            if row['cmdp'] and row['threads']==4:
                self.assertEqual(sc.worker_options(row), ['4','1','va','n16-p3'])
                self.assertEqual((row['first'],row['cap'],row['expected_packets']), (16,3,totals[row['m']]))
                self.assertEqual(full['expected_packets'],sc.HNSW_PACKETS[row['m']])
            else:
                self.assertEqual(row['expected_packets'], full['expected_packets'])
                self.assertEqual(row['policy'], 'full' if row['cmdp'] else 'off')
        self.plan('--full-list',exp='14a',invalid=True)
        self.assertEqual(self.plan('--m','64','--threads','4')[-1]['expected_packets'], '20602811')

    def test_14b_format(self):
        rows = self.plan('--dataset','books','--threads','4','--merci-format','both',exp='14b')
        self.assertEqual([(r['hint_format'],r['expected_packets']) for r in rows],
                         [('off','0'),('off','0'),('va','6441413'),('fid1','3220708')])
        repeated = self.plan('--merci-passes','10',exp='14b')
        self.assertEqual(sum(int(r['samples']) for r in repeated),270)
        self.assertEqual(repeated[8]['expected_packets'],'32207080')

    def test_invalid_panel_filters(self):
        for exp, opts in [('14a',('--dataset','kitchen')),('14a',('--m','16')),
                          ('14a',('--merci-passes','1')),('14a',('--case','hwpf')),
                          ('14b',('--m','32')),('14b',('--full-list',)),
                          ('14b',('--case','hw+sw')),('14b',('--pilot','--merci-passes','10'))]:
            self.plan(*opts, exp=exp, invalid=True)

    def test_burst_counts(self):
        from unittest.mock import patch
        row = next(r for r in matrix('14a', m=32, threads=[4]) if r['cmdp'])
        selection = dict(first=16,cap=3,evict=8<<30,stride=780)
        # Tail boundaries and a long list that must be capped at three.
        workers = [dict(worker=0,d22=1,d23=2,sent=2), dict(worker=1,d30=1,d31=1,sent=3),
                   dict(worker=2,d38=1,d39=1,sent=5), dict(worker=3,d64=1,sent=3)]
        with patch.dict(sc.HNSW_PACKETS,{32:32}), patch.dict(sc.WINDOW_PACKETS,{32:13}):
            sc.check_selection(row,selection,workers)
            for k in selection:
                with self.assertRaises(hw.SetupError):
                    sc.check_selection(row,{**selection,k:0},workers)
            for change in [dict(sent=4),dict(worker=0),dict(d65=1),dict(d22=-1),dict(d7=1)]:
                with self.assertRaises(hw.SetupError):
                    sc.check_selection(row,selection,workers[:-1]+[{**workers[-1],**change}])

    def test_matrix(self):
        rows = self.plan()
        self.assertEqual(len(rows), 54)
        self.assertEqual(len(set(label(r) for r in matrix('14'))), 54)
        for name, keys, modes in [('hnsw', ('d128-m32','d128-m48','d128-m64'), ('none','hw+sw','cmd-p')),
                                  ('merci', ('books','clothing','kitchen'), ('none','hwpf','cmd-p'))]:
            self.assertEqual([(r['dataset'], int(r['threads']), r['case']) for r in rows if r['app']==name],
                             [(k,n,m) for k in keys for n in (1,2,4) for m in modes])
        for r in rows:
            n, mode = int(r['threads']), r['case']
            self.assertEqual(r['worker_cpus'], ','.join(map(str,range(n))))
            self.assertEqual(r['hwpf'], str(int(mode in ('hwpf','hw+sw'))))
            self.assertEqual(r['swpf'], str(int(mode == 'hw+sw')))
            self.assertEqual(r['cmdp'], str(int(mode == 'cmd-p')))
            self.assertEqual(int(r['lines']), (9 if r['m']!='0' else 4)*int(r['cmdp']))
            self.assertEqual(r['samples'], '1' if r['app']=='hnsw' else '10')

    def test_subsets(self):
        pilot = self.plan('--pilot')
        self.assertEqual(len(pilot),18)
        self.assertEqual({r['dataset'] for r in pilot},{'d128-m32','kitchen'})
        self.assertTrue(all(r['samples']=='1' for r in pilot))
        self.assertEqual(len(self.plan('--merci-format','both')),63)
        self.assertEqual(len(self.plan('--case','cmd-p','--m','48','--threads','2')),2)
        self.assertEqual(len(self.plan('--dataset','clothing','--threads','1','4')),6)
        for opts in [('--threads','3'),('--threads','2','2'),('--dataset','books','--m','48'),
                     ('--app','merci','--case','hw+sw'),('--m','16','--case','hwpf'),
                     ('--pilot','--merci-passes','10')]:
            self.plan(*opts,invalid=True)

    def test_per_worker_tail(self):
        # Three of the four Books partitions have an odd number of queries.
        row = next(r for r in matrix('14', dataset='books', threads=[4], merci_passes=1) if r['cmdp'])
        sizes = sc.lengths(row['queries'],4)
        self.assertEqual(sum(k%2 for k in sizes),3)
        self.assertEqual(row['expected_packets'],3220708)
        self.assertEqual(sc.expected_packets(dict(row,hint_format='va')),6441413)

    def test_group_and_elapsed(self):
        row = dict(threads=2, queries=5)
        window = [dict(begin_ns=10,end_ns=40)]
        workers = [dict(repeat=0,worker=i,cpu_begin=i,cpu_end=i,first=3*i,limit=(3,5)[i],
                        begin_ns=10+i,end_ns=40-i) for i in range(2)]
        sc.check_workers(row, window, workers)
        for k in workers[1]:
            bad = copy.deepcopy(workers)
            bad[1][k] = 99
            with self.assertRaises(hw.SetupError):
                sc.check_workers(row,window,bad)
        with self.assertRaises(hw.SetupError):
            sc.check_workers(row,window,workers[:1])

    def test_normalize(self):
        rows = [dict(dataset='kitchen',threads=t,case=mode,seconds=s,queries=30)
                for t,mode,s in [(1,'none',6),(2,'none',4),(1,'cmd-p',5),(2,'cmd-p',2)]]
        self.assertEqual([r['speedup_vs_none'] for r in sc.normalize(rows)],[1,1,1.2,2])
        self.assertEqual(rows[-1]['queries_per_second'],15)
        with self.assertRaises(hw.SetupError):
            sc.normalize(rows[1:])

    def test_receipts(self):
        rows = list(matrix('14'))
        receipt = sc.programming(None, rows, BUILD_A)
        for bad in (dict(commit=BUILD_A),dict(programmer_success=False),dict(target='SPR5'),
                    dict(pof_sha256='01'*32)):
            with self.assertRaises(hw.SetupError):
                sc.validate_receipt({**receipt,**bad},rows,BUILD_A)

    def test_restore_signature(self):
        from unittest.mock import patch
        from app_runner import restore_feature_table
        regs = {105:sc.SIGNATURE|1, 106:123456, 107:1016319<<32|4}
        target = {105:sc.SIGNATURE, 106:0, 107:0}
        writes = []
        def write(bar, reg, value):
            writes.append(reg)
            bar[reg] = (sc.SIGNATURE | (value&1)) if reg == 105 else value
            self.assertEqual(bar[reg], value)
        with patch.object(hw, 'reg_read', lambda b,r:b[r]), patch.object(hw, 'reg_write', write):
            restore_feature_table(regs, target)
            restore_feature_table(regs, target)
            self.assertEqual(regs,target)
            self.assertEqual(writes,[105,106,107])

    def test_fid1_telemetry(self):
        row = next(r for r in matrix('14',dataset='kitchen',threads=[4],merci_passes=1) if r['cmdp'])
        ref = INPUTS['kitchen']
        n = row['expected_packets']
        a = {str(i):0 for i in range(108)}
        a.update({'95':IDLE,'68':5,'105':sc.SIGNATURE})
        b = dict(a)
        total = ref['hints_per_pass']*4-4
        b.update({'63':total,'69':ref['hints_per_pass']+ref['page_splits']-1,
                  '70':1,'72':1,'73':1,'89':16*n,'92':n,'96':n,'98':total-1,'101':1})
        info = dict(before=a,after=b,commit=sc.FID1)
        trace = [{'95':IDLE,'60':1<<31,'66':4096,'63':i*100,'time_ns':100000000*i,
                  'msr':47,'msr1':47,'msr2':47,'msr3':47,'105':sc.SIGNATURE|1,
                  '106':123456,'107':(ref['features']<<32)|4} for i in range(9)]
        args = (row, info, dict(csr66=4096,table_va=123456), [dict(repeat=0,begin_ns=1,end_ns=780000000)],trace)
        counters(*args)
        for dest,key in [(trace[2],k) for k in ('105','106','107','msr1','msr2','msr3','66')] + [
                (b,k) for k in ('105','106','107','89','96','69','98')]:
            dest[key] += 1
            with self.assertRaises(hw.SetupError):
                counters(*args)
            dest[key] -= 1


if __name__ == '__main__':
    unittest.main()
