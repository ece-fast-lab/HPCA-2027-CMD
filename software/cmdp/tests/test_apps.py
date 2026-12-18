"""Check the CMD-P application matrix and reject corrupted measurements offline."""
import csv
import io
from pathlib import Path
import subprocess
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cmdp_host as hw
import scaling
from app_validate import BUILD_A, IDLE, INPUTS, counters, label, matrix, read_log
from setup import AE


class AppTests(unittest.TestCase):
    def plan(self, exp, *flags, invalid=False):
        p = subprocess.run(['bash', AE/'scripts'/('exp-'+exp)/'run.sh', '--plan', *flags],
                           text=True, capture_output=True)
        self.assertEqual(p.returncode, 2 if invalid else 0, p.stderr)
        return list(csv.DictReader(io.StringIO(p.stdout), delimiter='\t'))

    def test_hnsw(self):
        rows = self.plan('13a')
        modes = {'none':(0,0,0), 'hwpf':(1,0,0), 'swpf':(0,1,0), 'hw+sw':(1,1,0), 'cmd-p':(0,0,1)}
        self.assertEqual([(int(r['dimension']), int(r['m']), r['case']) for r in rows],
                         [(d,m,c) for d in (128,256) for m in (16,32,48,64) for c in modes])
        for r in rows:
            self.assertEqual(tuple(int(r[k]) for k in ('hwpf','swpf','cmdp')), modes[r['case']])
            self.assertEqual(int(r['lines']), int(r['cmdp'])*(9 if r['dimension']=='128' else 17))
            self.assertEqual((r['queries'],r['samples']), ('100000','1'))
        self.assertEqual(self.plan('13a','--dimension','256','--m','64','--case','hw+sw'),rows[-2:-1])

    def test_merci(self):
        rows = self.plan('13b')
        self.assertEqual([(r['dataset'],r['case']) for r in rows],
                         [(d,c) for d in ('books','clothing','kitchen') for c in ('none','hwpf','cmd-p')])
        for r in rows:
            push = int(r['case']=='cmd-p')
            self.assertEqual(tuple(int(r[k]) for k in ('hwpf','swpf','cmdp','lines','lead_queries','samples')),
                             (int(r['case']=='hwpf'),0,push,4*push,4*push,1))
            self.assertEqual(r['hint_format'], 'fid1' if push else 'off')
            self.assertEqual(int(r['expected_packets']), push*((int(r['queries'])+1)//2))
        self.assertEqual(self.plan('13b','--dataset','kitchen'),rows[-3:])

    def test_figure13_sender_and_replay(self):
        for exp, count in [('13a', 8), ('13b', 3)]:
            controls = self.plan(exp, '--case', 'none')
            self.assertEqual(len(controls), count)
            for row in controls:
                self.assertTrue(all(row[key] == '0' for key in
                                    ('hwpf','swpf','cmdp','lines','expected_packets')))
                self.assertEqual(row['hint_format'], 'off')
            old = list(matrix(exp, legacy=True))
            self.assertEqual(len(old), 32 if exp == '13a' else 6)
            self.assertTrue(all('hint_format' not in r and r['case'] != 'none' for r in old))
        rows = list(matrix('13b', case='cmd-p'))
        self.assertEqual([r['expected_packets'] for r in rows], [3220707, 412613, 1124465])
        self.assertEqual([scaling.worker_options(r) for r in rows], [['1','fid1']]*3)
        va = next(matrix('13b', 'cmd-p', dataset='kitchen', merci_format='va', merci_passes=10))
        self.assertEqual(scaling.worker_options(va), ['10','va'])
        self.assertEqual(va['expected_packets'], 22489290)
        self.assertEqual(self.plan('13b','--case','cmd-p','--dataset','books')[0]['hint_format'],'fid1')
        graphs = list(matrix('13a', case='cmd-p', dimension=256))
        self.assertEqual([r['expected_packets'] for r in graphs], [5442280,11073422,16531589,21630108])
        self.assertTrue(all(scaling.worker_options(r) == [] for r in graphs))
        self.plan('13b','--merci-passes','3',invalid=True)
        self.plan('13a','--merci-format','fid1',invalid=True)

    def test_normalized_controls(self):
        for exp, count in [('13a', 40), ('13b', 9)]:
            rows = list(matrix(exp))
            for row in rows:
                row['seconds'] = 2 if row['case'] == 'none' else 1
            scaling.normalize(rows)
            self.assertEqual(len(rows), count)
            for row in rows:
                self.assertEqual(row['speedup_vs_none'], 1.0 if row['case'] == 'none' else 2.0)
                if exp == '13b' and row['cmdp']:
                    self.assertEqual(row['hint_format'], 'fid1')
                    self.assertEqual(row['samples'], 1)

    def test_no_prefetch_control(self):
        for exp in ('13a', '13b'):
            row = next(matrix(exp, 'none'))
            a = {str(i):0 for i in range(108)}
            a.update({'95':IDLE, '68':5, '105':scaling.SIGNATURE})
            b = dict(a)
            info = dict(before=a,after=b,commit=scaling.FID1)
            trace = [dict(a, time_ns=100000000*i, msr=hw.HWPF_MASK) for i in range(8)]
            args = (row,info,dict(csr66=0),[dict(repeat=0,begin_ns=1,end_ns=650000000)],trace)
            counters(*args)
            for obj, key in [(b,'96'),(b,'63'),(trace[2],'60'),(trace[2],'105'),(trace[2],'msr')]:
                obj[key] += 1
                with self.assertRaises(hw.SetupError):
                    counters(*args)
                obj[key] -= 1

    def test_filters(self):
        for exp,flags in [('13b',['--case','swpf']), ('13b',['--m','16']), ('13a',['--m','8']),
                          ('13a',['--dataset','books']), ('13a',['--dim','512']), ('13b',['--case','hw+sw'])]:
            self.plan(exp,*flags,invalid=True)

    def test_manifest(self):
        rows = [*matrix('13a'),*matrix('13b')]
        self.assertEqual(len({label(r) for r in rows}),49)
        self.assertEqual({r['dataset'] for r in rows},set(INPUTS))
        for r in rows:
            self.assertEqual((r['cpu'],r['node'],r['membind'],r['threads']),(16,1,0,1))
        for ref in INPUTS.values():
            for key in ('sha256','answers_sha256'):
                self.assertEqual(len(bytes.fromhex(ref[key])),32)

    def test_wrong_merci_worker(self):
        row = next(matrix('13b','cmd-p',dataset='kitchen',merci_passes=10))
        ref = INPUTS['kitchen']
        info = dict(buffers=dict(source_pa=4096))
        text = ('APP13 va=8192 pa=4096 csr66=4096 cpu=16 hwpf=0 swpf=0 cmdp=1\n'
                'MERCI_RUN features={features} queries={queries} lookups={lookups} '
                'hints_per_pass={hints_per_pass} dimension=64 lines=4 lead=4 adaptive=0 '
                'paired_ids=1 fence_each=0 table_va=10368 arena_bytes=5000000000\n').format(**ref)
        text += ''.join(f'MERCI_WINDOW repeat={i} begin_ns={2*i+1} end_ns={2*i+2} cpu_begin=16 cpu_end=16\n'
                        for i in range(10))
        read_log(text,row,info)
        for k,v in [('paired_ids=1','paired_ids=0'),('fence_each=0','fence_each=1'),('lead=4','lead=2'),('cpu_end=16','cpu_end=1'),
                    ('repeat=9','repeat=8'),('csr66=4096','csr66=10'),('hwpf=0','hwpf=1')]:
            with self.assertRaises(hw.SetupError):
                read_log(text.replace(k,v),row,info)

    def test_corrupt_counters(self):
        row = next(matrix('13a','cmd-p',legacy=True))
        a = {str(i):0 for i in range(105)}
        a.update({'95':IDLE,'68':5})
        b = dict(a)
        b.update({'63':711,'69':79,'70':1,'72':1,'73':1,'89':80,'92':10,'96':10,'98':355,'101':356})
        info = dict(before=a,after=b,commit=BUILD_A)
        trace = [{'95':IDLE,'60':1 << 31,'66':4096,'63':100*i,'msr':hw.HWPF_MASK,
                  'time_ns':i*200000000} for i in range(8)]
        args = (row,info,dict(csr66=4096),[dict(repeat=0,begin_ns=1,end_ns=1300000000)],trace)
        counters(*args)
        for k in ('95','96','70','77','87','104','98','89'):
            b[k] += 1
            with self.assertRaises(hw.SetupError):
                counters(*args)
            b[k] -= 1
        b['69'] = 1
        with self.assertRaises(hw.SetupError):
            counters(*args)
        b['69'] = 79
        trace[3]['63'] = trace[2]['63']
        with self.assertRaises(hw.SetupError):
            counters(*args)


if __name__ == '__main__':
    unittest.main()
