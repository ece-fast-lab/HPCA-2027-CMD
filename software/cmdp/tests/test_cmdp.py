"""Offline tests with small deterministic analogues of a capture."""
import copy
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cmdp_host import SetupError
from validate import matrix, samples, counters, check_diag, BASELINE, BUILD_A, IDLE, MASK


def fixture(exp='12b', name='cxl-cmdp'):
    row = next(matrix(exp, name))
    chase = exp == '12a'
    count = 16000 if chase else 8192 * 3000
    base = 0x710000000000
    total = count * 6
    data = dict(type='mapping', node=row['node'], size=row['size_mib'] << 20, va=base,
                pa=0x8200000000, chase=int(chase), cmdp=row['cmdp'], csr66=base-0x8200000000)
    events = [data]
    for i in range(6):
        events.append(dict(type='sample', index=i, begin_ns=i*500000000,
                           end_ns=(i+1)*500000000, operations=count))
    turns, tail = divmod(total, data['size']//8)
    expected = (base + total * 64 if chase else
                (turns * (1 << 26) * ((1 << 27)+1) + tail*(tail+1)//2) & MASK)
    packets = total // (8 if chase else 8192) if row['cmdp'] else 0
    events.append(dict(type='check', actual=expected, expected=expected, packets=packets,
                       cpu=16, tail=0, operations=total))
    before = {str(i):0 for i in range(105)}
    before.update({'95':IDLE, '68':5})
    after = before.copy()
    if row['cmdp']:
        after.update({'63':300, '69':90, '70':10, '92':packets-1, '96':packets,
                      '97':1, '98':100, '101':200})
    info = dict(before=before, after=after, commit=BASELINE)
    tr = [{'time_ns':i*200000000, '60':row['cmdp']<<31, '63':i*20*row['cmdp'], '95':IDLE,
           '66':data['csr66'], 'msr':0 if row['hwpf'] else 47} for i in range(16)]
    return row, events, info, tr


class CmdpTest(unittest.TestCase):
    def test_run_dispatch(self):
        import runner
        from unittest.mock import patch
        for exp, n in (('12a', 30), ('12b', 5)):
            with patch.object(sys, 'argv', ['runner.py', exp, '--run']), patch.object(
                    runner, 'run', autospec=True) as run, patch.object(runner.signal, 'signal'):
                runner.main()
                run.assert_called_once()
                self.assertEqual(len(run.call_args.args[1]), n)

    def test_both_workloads(self):
        for exp in ('12a', '12b'):
            for name in ('local','local-hwpf','cxl','cxl-hwpf','cxl-cmdp'):
                row, events, info, tr = fixture(exp, name)
                self.assertEqual(len(samples(row, events)), 5)
                self.assertEqual(counters(row, events, info, tr)['accepted_writes'], 300*row['cmdp'])

    def test_checksum_and_pointer(self):
        for exp in ('12a','12b'):
            row, ev, *_ = fixture(exp)
            ev[-1]['actual'] += 1
            ev[-1]['expected'] += 1
            self.assertRaises(SetupError, samples, row, ev)

    def test_missing_or_empty_sample(self):
        row, ev, *_ = fixture()
        self.assertRaises(SetupError, samples, row, ev[1:])
        ev[2]['operations'] = 0
        self.assertRaises(SetupError, samples, row, ev)

    def test_cmdp_only(self):
        r, ev, info, tr = fixture()
        tr[7]['msr'] = 0
        self.assertRaises(SetupError, counters, r, ev, info, tr)

    def test_no_push_control(self):
        r, ev, info, tr = fixture('12a','local')
        info['after']['63'] = 1
        self.assertRaises(SetupError, counters, r, ev, info, tr)

    def test_offset(self):
        r, ev, info, tr = fixture()
        ev[0]['csr66'] += 4096
        self.assertRaises(SetupError, samples, r, ev)
        self.assertRaises(SetupError, counters, r, ev, info, tr)

    def test_stopped_or_stale_counter(self):
        r, ev, info, tr = fixture()
        tr[5]['63'] = tr[4]['63']
        self.assertRaises(SetupError, counters, r, ev, info, tr)
        self.assertRaises(SetupError, counters, r, ev, info, tr[:8])

    def test_credit_limit_and_errors(self):
        check_diag(IDLE + 480 + (480<<10))
        for extra in (481, 481<<10, 1<<20, 1<<23, 1<<24):
            self.assertRaises(SetupError, check_diag, IDLE + extra)
        r, ev, info, tr = fixture()
        for key in ('62','74','75','87','88','95'):
            bad = copy.deepcopy(info)
            bad['after'][key] += 1
            self.assertRaises(SetupError, counters, r, ev, bad, tr)

    def test_wide_counter(self):
        r, ev, info, tr = fixture()
        info['after']['63'] += 1 << 32
        self.assertEqual(counters(r, ev, info, tr)['accepted_writes'], (1<<32)+300)

    def test_build_a(self):
        r, ev, info, tr = fixture()
        info['commit'] = BUILD_A
        self.assertEqual(counters(r, ev, info, tr)['busy_packet_drops'], 1)
        for reg in ('92','96','97','98','101','104'):
            bad = copy.deepcopy(info)
            bad['after'][reg] += 1
            self.assertRaises(SetupError, counters, r, ev, bad, tr)


if __name__ == '__main__':
    unittest.main()
