"""Synthetic checks. No hardware access."""
import unittest
from unittest.mock import patch
import time
import json
import reclaim_reset as rr
import collections
import tempfile
from pathlib import Path
import sys
sys.path.append(str(Path(__file__).resolve().parents[3] / "scripts/exp-10d"))
from observations import count_worker_pages, check_snc2_memory, validate_writer
from collect import CASES, TOTAL, PERIODS, SHIFTS, WARMUP, plan, duration, measurements, parse

def mock(p):
    lines,trace=[],[]
    zone=1
    total=0
    for i in range(1,duration(p)+1):
        reads = 1200000000 if i<=WARMUP else (1000000000 if (i-WARMUP-1)%p>=p-2 else 300000000)
        total+=reads
        lines.append(f'sample={i} reads={reads} elapsed_ns=1000000000')
        trace.append(dict(elapsed_s=i,helper_pages=i*180000,submitted_pages=i*200000,node0_demoted_system=i,helper_ns=i*100))
        if i>=WARMUP:
            lines.append(f'probe={i} region={zone} dram=4000 cxl=96 unknown=0 errno=0 cost_ns=1 mono_ns={2*i}')
            if i<duration(p) and (i-WARMUP)%p==0:
                zone=3-zone
                lines.append(f'probe={i} region={zone} dram=100 cxl=3996 unknown=0 errno=0 cost_ns=1 mono_ns={2*i+1}')
                lines.append('moved hotset')
    lines.extend([f'total op count: {total}',f'ops: {total/duration(p):.6f}'])
    return '\n'.join(lines),trace

class Tests(unittest.TestCase):
    def test_output_storage(self):
        import os
        from sweep import output_storage
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp).resolve()/'result-rev-a'
            base=target/'rerun-sample/iteration-1'
            (base/'exp-10d').mkdir(parents=True)
            with patch.dict(os.environ, CMD_AE_OUTPUT_DIR=str(target), CMD_AE_RESULTS=str(base),
                            CMD_GUPS_CXL_NODE='2'):
                self.assertEqual(output_storage(7, False),target/'exp-10d-snc2-7s')
                self.assertEqual(output_storage(7, True),base/'exp-10d')
                with patch.dict(os.environ, CMD_AE_OUTPUT_DIR=tmp), self.assertRaises(RuntimeError):
                    output_storage(7, True)
                (base/'exp-10d').rmdir()
                (base/'exp-10d').symlink_to(target, target_is_directory=True)
                with self.assertRaises(RuntimeError):
                    output_storage(7, True)

    def test_lock_transfer(self):
        import os, fcntl
        from sweep import handoff
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'campaign.lock'
            with patch.object(handoff,'CAMPAIGN',path), path.open('a') as holder, path.open('a') as contender:
                fcntl.flock(holder,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with handoff.campaign_lock(os.dup(holder.fileno())):
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with (Path(tmp)/'other.lock').open('a') as other, self.assertRaises(RuntimeError):
                    handoff.campaign_lock(other.fileno())

    def test_cache(self):
        from collect import check_cache
        text = 'L3CA COS0 => MASK 0x7fff\n' + ''.join(
            f'Core {n}, L2ID {n}, L3ID 0 => COS0\n' for n in range(32))
        with tempfile.TemporaryDirectory() as tmp:
            cache=Path(tmp)/'pqos.log'
            cache.write_text(text)
            check_cache(cache)
            for wrong in (text.replace('0x7fff','0x7fc0'),text.replace('=> COS0','=> COS1',1),''):
                cache.write_text(wrong)
                with self.assertRaises(ValueError):
                    check_cache(cache)

    def test_module_transition(self):
        from sweep import handoff as h
        from contextlib import nullcontext
        from unittest.mock import Mock
        idle = {'issued_copy_groups':123,'csr':{'35':123},'valid':True}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            module=root/'module'
            version=[h.STANDARD]
            def create():
                module.mkdir()
                (module/'refcnt').write_text('0')
                (module/'holders').mkdir()
            def swap(cmd,check):
                self.assertTrue(check)
                if cmd==['rmmod','page_migrate']:
                    (module/'refcnt').unlink()
                    (module/'holders').rmdir()
                    module.rmdir()
                    version[0]=None
                elif cmd==['insmod',h.STANDARD]:
                    version[0]=h.STANDARD
                    create()
                else:
                    self.fail(str(cmd))
            create()
            mask=root/'mglru'
            mask.write_text('0x0007')
            with patch.object(h,'lock',side_effect=lambda name:nullcontext()), \
                 patch.object(h,'MODULE',module), patch.object(h,'PROGRESS',root/'progress'), \
                 patch.object(h,'MGLRU',mask), patch.object(h,'check_idle'), \
                 patch.object(h,'check_helpers',side_effect=lambda:version[0]), \
                 patch.object(h,'idle_report',return_value=idle) as current, \
                 patch.object(h,'graph_report',return_value=idle), \
                 patch.object(h.subprocess,'run',side_effect=swap) as change:
                workloads=Mock()
                (module/'refcnt').write_text('1')
                with self.assertRaises(RuntimeError):
                    h.prepare(root,True,workloads)
                (module/'refcnt').write_text('0')
                current.return_value=dict(idle,issued_copy_groups=124)
                with self.assertRaises(RuntimeError):
                    h.prepare(root,True,workloads)
                change.assert_not_called()
                current.return_value=idle
                restore=h.prepare(root,True,workloads)
                self.assertEqual(restore,h.STANDARD)
                self.assertFalse(module.exists())
                create()
                version[0]=h.PRIVATE
                (root/'final-idle.json').write_text(json.dumps(idle))
                h.finish(root,restore,workloads)
                self.assertEqual(version[0],h.STANDARD)
                self.assertEqual(change.call_count,3)
                self.assertTrue(json.loads((root/'cleanup.json').read_text())['loaded_after'])
                self.assertTrue(workloads.called)

    def test_matrix(self):
        seq=list(plan())
        self.assertEqual(len(set(seq)),TOTAL)
        self.assertEqual(sum(duration(p) for _,p,_,_ in seq),768)
        self.assertEqual(TOTAL,6)
        self.assertEqual(PERIODS,(7,8,11))
        for seconds,total in ((7,128),(8,142)):
            short=list(plan(seconds))
            self.assertEqual(len(short),6)
            self.assertEqual([(r,c) for _,_,r,c in short],[(r,c) for _,_,r,c in seq])
            self.assertTrue(all(p==seconds and duration(p)==total and stage==f'p{seconds:02d}-r{r}' for stage,p,r,_ in short))
        with self.assertRaises(ValueError):
            list(plan(6))
        self.assertEqual([(p,r,c) for _,p,r,c in seq],
            [(7,1,'type2-both-opt-512'),(7,1,'ucr-512'),(7,1,'ucr-1'),
             (7,2,'ucr-512'),(7,2,'ucr-1'),(7,2,'type2-both-opt-512')])
    def test_snc2_guard(self):
        text = ('010000 file=/lib/libc.so N1=100\n020000 heap anon=5 N0=5\n'
                '030000 default anon=3145728 dirty=3145728 N0=2000000 N2=1145728')
        self.assertEqual(count_worker_pages(text,2), [2000000,1145728])
        self.assertEqual(count_worker_pages(text.replace('N2=', 'N1='),1), [2000000,1145728])
        with self.assertRaises(ValueError):
            count_worker_pages(text.replace('N2=1145728','N1=1 N2=1145727'),2,complete=False)
        with self.assertRaises(ValueError):
            count_worker_pages(text.replace('N2=1145728','N2=50'),2)
        check_snc2_memory({0:1000,1:0,2:500},'0,2')
        for mem, allowed in [({0:1000,1:1,2:499},'0,2'), ({0:1000,2:500},'0,2'),
                             ({0:1000,1:0,2:500},'0-2')]:
            with self.assertRaises(ValueError):
                check_snc2_memory(mem,allowed)

    def test_writer(self):
        cmd = dict(manager_cgroup='/sys/fs/cgroup/cmd-ae-10d-manager-33',writer_mems='0,2')
        marker = 'Migration writer ready tid=42 cpu=31 mems=0,2\n'
        log = marker+'Tracker enabled: value'
        placement = dict(pid=41, writer_tid='42', thread_cpus={'41':'31','42':'31'},
                         thread_mems={'41':'0-2','42':'0,2'}, memory={'heap':'bind:1','stack':'bind:1'},
                         writer_tids=['42'], writer_cpus='31', writer_mems='0,2',
                         writer_group='0::/cmd-ae-10d-manager-33/writer')
        validate_writer(placement,cmd,log)
        for patch in [dict(writer_tid='41'),dict(writer_tids=['41','42']),dict(writer_group='0::/'),
                      dict(writer_mems='0-2'),dict(thread_mems={'41':'0,2','42':'0,2'}),
                      dict(writer_cpus='30')]:
            with self.assertRaises(ValueError):
                validate_writer(dict(placement,**patch),cmd,log)
        for bad in ['Tracker enabled: value\n'+marker,log+marker,'Tracker enabled: value']:
            with self.assertRaises(ValueError):
                validate_writer(placement,cmd,bad)

    def test_recovery(self):
        clean=dict(boot='test', n0_flag=0, mglru='0x0000', demotion='true', oom_kill=0, pswpout=0)
        stuck=dict(clean,n0_flag=1)
        def reclaim(folder,audit,poll):
            audit.update(removed=True, fsynced=True, file0_reduction=rr.MIB, pgsteal_bytes=rr.SMALL_REQUEST,
                         request_bytes=rr.SMALL_REQUEST, populate_bytes=rr.SMALL_CACHE)
            poll()

        for states, calls, good in [([clean],0,True),([stuck,clean],1,True),([stuck,stuck],1,False),
                                    ([dict(stuck,pswpout=1)],0,False)]:
            with self.subTest(states=states), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(rr,'host',side_effect=states), patch.object(time,'sleep'), \
                 patch.object(rr,'reclaim_small',side_effect=reclaim) as request:
                folder=Path(tmp)
                args=folder,time.monotonic()-5.1,clean,lambda:None,lambda x:None
                if good:
                    rr.before_tracking(*args)
                    gate=folder/'before_manager_flag.json'
                    gate.write_text(json.dumps(dict(flag=0,elapsed_s=6)))
                    rr.verify_recovery(folder)
                    gate.write_text(json.dumps(dict(flag=1,elapsed_s=6)))
                    with self.assertRaises(RuntimeError):
                        rr.verify_recovery(folder)
                else:
                    with self.assertRaises(RuntimeError):
                        rr.before_tracking(*args)
                self.assertEqual(request.call_count,calls)
                self.assertEqual(json.loads((folder/'recovery.json').read_text())['passed'],good)

    def test_metrics(self):
        for p in PERIODS:
            text,trace=mock(p)
            seq,probes,win,stats=measurements(text,p,trace)
            self.assertEqual([row['switch_s'] for row in win],list(range(30,duration(p),p)))
            self.assertEqual(len(probes),SHIFTS*(p+1)+1)
            self.assertEqual(stats['new_hot_sustained'],SHIFTS)
            self.assertEqual(win[-1]['helper_pages'],p*180000)
            self.assertEqual(win[-1]['demotions_system'],p)
            self.assertEqual(stats['final2_mqps'],1000)
            self.assertAlmostEqual(stats['avg_mqps'],(300*(p-2)+2000)/p,3)
            self.assertEqual(win[-1]['first_900m'],p-1)
            for bad in [text.replace('errno=0','errno=1',1),text.replace('moved hotset','',1),
                        text.replace('sample=1 ','sample=2 ',1),text.rsplit('\n',1)[0],
                        text.replace('region=2','region=1',1)]:
                with self.assertRaises(ValueError):
                    parse(bad,p)
            old=text.replace('dram=100 cxl=3996','dram=4000 cxl=96')
            self.assertEqual(measurements(old,p,trace)[3]['new_hot_sustained'],0)

if __name__=='__main__':
    unittest.main()
