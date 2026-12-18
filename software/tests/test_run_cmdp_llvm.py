"""Hardware-free launcher checks. Use --offline for worker/packet equivalence."""
from collections import Counter
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import run_cmdp_llvm as runner
import run_cmdp as manual


class Plans(unittest.TestCase):
    def test_full(self):
        jobs, plan = runner.build_plan(runner.options(['1']))
        self.assertEqual([len(job[-1]) for job in jobs], [40, 9, 27, 27])
        for exp, _, _, rows in jobs:
            self.assertEqual([{k:str(v) for k, v in r.items()} for r in rows], manual.matrix(exp))
        self.assertEqual(len(plan.splitlines()), 104)
        self.assertTrue(all('llvm' in line for line in plan.splitlines()[1:]))
        hints = [r for *_, rows in jobs for r in rows if r['cmdp']]
        self.assertEqual(Counter(r['hint_format'] for r in hints), {'va':17, 'fid1':12})
        self.assertTrue(all(r['lines'] == r['dimension']//16 + bool(r['m']) for r in hints))

    def test_filters(self):
        jobs, _ = runner.build_plan(runner.options(['--experiment','exp-14a','--m','48',
                                                     '--threads','4','--case','cmd-p']))
        self.assertEqual([r['case'] for r in jobs[0][-1]], ['none','cmd-p'])
        self.assertEqual(jobs[0][-1][-1]['policy'], 'n16-p3')
        jobs, _ = runner.build_plan(runner.options(['2','--experiment','exp-13']))
        self.assertEqual(sum(len(j[-1]) for j in jobs), 98)

    def test_offline_separation(self):
        self.assertFalse(runner.options([]).live)
        self.assertFalse(runner.options(['1','--offline']).live)
        self.assertTrue(runner.options(['1']).live)
        with contextlib.redirect_stdout(io.StringIO()), patch.object(runner,'execute') as live:
            runner.main(['1','--plan'])
            live.assert_not_called()
        for args in (['0'], ['--experiment','exp-12'], ['--m','32'],
                     ['--experiment','exp-14b','--dim','128'], ['--replay','foo']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                runner.options(args)

    def test_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts = runner.options(['1','--output-dir',tmp])
            jobs, _ = runner.build_plan(opts)
            self.assertEqual(runner.output(opts,jobs),Path(tmp))
            latest = Path(tmp)/'exp-13a-data/latest'
            latest.mkdir(parents=True)
            runner.save(latest/'source.json', {'origin':'measured'})
            with self.assertRaises(ValueError):
                runner.output(opts,jobs)
            runner.save(latest/'source.json', {'backend':'llvm'})
            runner.output(opts,jobs)


if __name__ == '__main__':
    unittest.main()
