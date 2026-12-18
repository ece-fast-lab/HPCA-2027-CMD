#!/usr/bin/env python3
"""Measure fixed-rate GUPS recovery on SPR4 after a 30 s warmup."""
import argparse
from contextlib import contextmanager
import csv
import ctypes
import mmap
import io
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
AE = HERE.parents[1]
LIB = AE/'software/cmdc/gups'
sys.path.insert(0, str(LIB))
from collect import DEFAULT_PERIOD, LEGACY_PERIOD, PERIODS, check_cache, cxl_node, CASES, ARGS, WARMUP, SHIFTS, TOTAL, duration, plan, write_csv
TOOLS = LIB/'testing_scripts/test_page_mig'
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(HERE/'setup'))
from setup_m5_dsa import check_topology
import manager_profile
from sweep_runtime import command, dump, lock, process_is_held, require, save, snapshot, stop_manager
from parse_log import parse_lines
from validate_dsa_timing import activity

import reclaim_reset
from observations import anonymous_memory, check_snc2_memory, worker_placement, Progress, live_manager, summarize, STRICT, BOOT, MOVES, MGLRU
from setup_m5_dsa import check_idle
from datetime import datetime, timezone
import hashlib

import handoff
from handoff import RELEASE
CGROOT = Path('/sys/fs/cgroup')
DEMOTION = Path('/sys/kernel/mm/numa/demotion_enabled')
INTERRUPTED = False


def interrupt(_sig, _frame):
    global INTERRUPTED
    INTERRUPTED = True


def matrix(interval=DEFAULT_PERIOD):
    stream = io.StringIO()
    writer = csv.writer(stream, delimiter='\t',lineterminator='\n')
    writer.writerow(('stage','repeat','case','mode','batch','warmup_s','period_s','shifts','duration_s'))
    for stage,period,repeat,case in plan(interval):
        writer.writerow((stage,repeat,case,*CASES[case],WARMUP,period,SHIFTS,duration(period)))
    return stream.getvalue()


def record_placement(folder, cg, phase, expected, proc=None):
    # The kernel prints node lists as ranges, so nodes 0 and 1 read back as 0-1.
    mems = (cg/'cpuset.mems.effective').read_text().strip()
    cpus = (cg/'cpuset.cpus.effective').read_text().strip()
    demotion = DEMOTION.read_text().strip()
    balancing = Path('/proc/sys/kernel/numa_balancing').read_text().strip()
    mglru=MGLRU.read_text().strip()
    save(folder/f'placement_{phase}.json', dict(mems=mems,cpus=cpus,demotion=demotion,numa_balancing=balancing,mglru=mglru))
    require(int(mglru,0)==0, f'{phase}: expected MGLRU off')
    require(mems == expected and cpus == '0-31' and demotion in ('true','1') and balancing == '0',
            f'{phase}: unexpected placement or migration policy')
    if proc:
        for attr in ('numa_maps','status'):
            (folder/f'gups_{attr}_{phase}.txt').write_bytes((Path('/proc')/str(proc.pid)/attr).read_bytes())


def require_idle_workloads():
    busy = subprocess.run(['pgrep','-x','gups64-r|bc|bfs|cc|m5_manager|redis-server|memcached|tarantool'],
                          capture_output=True, text=True)
    require(busy.returncode == 1, 'another workload or manager may be active: ' + busy.stdout)


def verify_migration(d, case):
    mode, batch = CASES[case]
    states = [json.loads((d/f'static_m5_{p}.json').read_text()) for p in ('before','after')]
    require(all(s['valid'] and s['cxl_offload_mode'] == str(mode) and
                s['outer_batch_size'] == str(batch) for s in states), 'migration selectors changed')
    require(states[1]['csr']['3'] > states[0]['csr']['3'], 'tracker produced no PFNs')
    groups = states[1]['csr']['35'] - states[0]['csr']['35']
    before, after = [activity(d/f'migrate_copy_{p}.txt') for p in ('before','after')]
    delta = {k:after[k]-v for k,v in before.items()}
    raw = (d/'log_time.txt').read_text()
    frame = parse_lines(raw.splitlines(), 32)
    require(frame.metadata['status'] == 'validated_frame', 'incomplete experiment timing frame')
    backend = 'cxl' if mode else 'cpu'
    c = frame.counters
    require(c[f'{backend}_m5_batch_cnt'] > 0, 'selected migration backend had no activity')
    helper = re.findall(r'\bmigration calls=(\d+) bytes=(\d+) ns=(\d+)',raw)
    manager_log = (d/'manager.log').read_text()
    requests = re.findall(r'completed_requests=(\d+) submitted_request_pages=(\d+)', manager_log)
    require('M5 exit status=0' in manager_log and 'migration_inflight=0' in manager_log and
            'PCM child reaped' in manager_log and len(helper) == len(requests) == 1,
            'incomplete manager drain or request counters')
    calls, nbytes, _ = map(int, helper[0])
    completed, submitted = map(int, requests[0])
    pages, remainder = divmod(nbytes, 4096)
    require(calls == completed > 0 and not remainder and 0 < pages <= submitted and
            c['offload_all_cnt'] >= pages, 'invalid helper promotion accounting')
    if mode:
        copied = delta['cxl_pages']
        tiny = c['offload_issue_too_small_cnt']
        require(groups > 0 and 4*groups <= copied <= 32*groups and copied == c['cxl_m5_cxl_pages']
                and delta['cpu_pages'] == delta['fallback_pages'] and delta['fallback_batches'] == tiny
                and tiny <= delta['fallback_pages'] <= 3*tiny and delta['dsa_pages'] == delta['copy_errors'] == 0,
                'Type2 completion or fallback accounting failed')
    else:
        require(groups == 0 and all(v == 0 for v in delta.values()), 'CPU case used offload')
    return dict(case=case, passed=True, successful_pages=pages, system_wide_pages=c['offload_all_cnt'], copy_delta=delta,
                completion_groups=groups)


class ManagerLog:
    """Keep manager writes in an existing page-cache range until it drains."""
    size = 256 * 1024

    def __init__(self, path):
        self.stream = path.open('x+b', buffering=0)
        try:
            self.stream.truncate(self.size)
            self.pages = mmap.mmap(self.stream.fileno(), self.size)
            self.pages[:] = bytes(self.size)
            addr = ctypes.addressof(ctypes.c_char.from_buffer(self.pages))
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.mlock(ctypes.c_void_p(addr), ctypes.c_size_t(self.size)) != 0:
                raise OSError(ctypes.get_errno(), 'mlock of manager log failed')
            self.stream.seek(0)
        except BaseException:
            if hasattr(self, 'pages'):
                self.pages.close()
            self.stream.close()
            raise

    def close(self):
        # stdout and stderr share this file offset, including PCM output.
        used = self.stream.tell()
        self.pages.close()
        self.stream.truncate(used)
        self.stream.close()
        require(used < self.size, 'manager output exceeded the locked log reserve')


@contextmanager
def manager_cpuset(cxl):
    """Leave the other threads under numactl's node 1 binding on SNC-2."""
    if cxl != 2:
        yield None
        return
    parent = CGROOT/f'cmd-ae-10d-manager-{os.getpid()}'
    writer = parent/'writer'
    parent.mkdir()
    try:
        # numactl pins the manager. Its PCM subprocess briefly visits each CPU.
        put(parent/'cpuset.cpus','0-31')
        put(parent/'cpuset.mems','0-2')
        writer.mkdir()
        put(writer/'cgroup.type','threaded')
        (parent/'cgroup.subtree_control').write_text('+cpuset\n')
        put(writer/'cpuset.cpus','31')
        put(writer/'cpuset.mems','0,2')
        for group, kind, mems, cpus in [(parent,'domain threaded','0-2','0-31'),
                                         (writer,'threaded','0,2','31')]:
            require((group/'cgroup.type').read_text().strip()==kind and
                    (group/'cpuset.cpus.effective').read_text().strip()==cpus and
                    (group/'cpuset.mems.effective').read_text().strip()==mems,
                    f'unexpected effective cpuset in {group}')
        yield parent
    finally:
        # Never relocate an active process on a drain failure.
        for _ in range(50):
            if 'populated 0' in (parent/'cgroup.events').read_text():
                if writer.exists():
                    writer.rmdir()
                parent.rmdir()
                break
            time.sleep(.1)
        else:
            raise RuntimeError(f'live manager left in {parent}, inspect before continuing')


def manager_command(argv, parent):
    if parent is None:
        return argv
    return ['bash','-ec','echo "$$" > "$1/cgroup.procs"; shift; exec "$@"',
            'manager',str(parent),*argv]


def run_case(folder, case, period, parent):
    sampler = 'auto'
    DURATION = duration(period)
    binary = AE/'build/exp-10d/gups64-r'
    cxl = cxl_node()
    manager_prefix = manager_profile.prefix(cxl)
    initial_mems = released_mems = '0,2' if cxl==2 else '0-1'
    trace = None
    verified = False
    mode, batch = CASES[case]
    require_idle_workloads()
    folder.mkdir()
    cg = CGROOT/f'cmd-ae-10d-{os.getpid()}'
    cg.mkdir()
    workload = manager = log_buffer = None
    drained = True
    try:
        (cg/'cpuset.cpus').write_text('0-31\n')
        (cg/'cpuset.mems').write_text(initial_mems+'\n')
        (cg/'memory.max').write_text(str(100 << 30))
        record_placement(folder,cg,'before',initial_mems)
        reclaim_reset.reset(folder,note)
        os.sync()
        Path('/proc/sys/vm/drop_caches').write_text('3\n')
        reclaim_reset.settle(folder,note,lambda:INTERRUPTED)
        require_idle_workloads()
        check_idle()
        snapshot(folder,'before',mode,batch)
        free_kib = sum(int(re.search(r'MemFree:\s+(\d+)',f.read_text())[1]) for f in
                       (Path(f'/sys/devices/system/node/node{n}/meminfo') for n in (0,cxl)))
        require(free_kib >= (16 << 20), 'less than 16 GiB free across both nodes after drop_caches')
        Path('/proc/cxl_migrate_batch').write_text('2048\n')
        Path('/proc/hppb_ctrl').write_text('0\n')
        argv = ['bash','-c','echo "$$" > "$1/cgroup.procs" && shift && exec "$@"',
                'gups',str(cg),str(binary),'16','move',str(period)]
        env = dict(os.environ, GUPS_DURATION=str(DURATION), CMD_AE_GUPS_HOLD='1')
        for name in ('GUPS_HUGEPAGES','GUPS_HUGEPAGES_1GB'):
            env.pop(name,None)
        manager_path = manager_profile.MANAGER
        mgr = [*manager_prefix, str(manager_path), *ARGS]
        save(folder/'commands.json',dict(workload=argv, manager=mgr,
             pre_manager_reclaim=reclaim_reset.RECOVERY if cxl==2 else None,
             manager_cgroup=str(parent) if parent else None,
             writer_mems='0,2' if parent else None, sampler=sampler, cxl_node=cxl, gups_mems=initial_mems, allocation='kernel-default', working_set_gib=12, hotspot_gib=6, duration_s=DURATION, warmup_s=WARMUP, period_s=period, shifts=SHIFTS))
        log_buffer = ManagerLog(folder/'manager.log')
        trace = Progress(folder, cg, period)
        prelaunch=reclaim_reset.host()
        save(folder/'prelaunch.json',prelaunch)
        require(not INTERRUPTED and prelaunch['n0_flag']==0 and prelaunch['kswapd0_state']=='S'
                and int(prelaunch['mglru'],0)==0 and prelaunch['demotion'] in ('true','1'),
                'host state changed before GUPS launch')
        note(f"Launching {case}, node 0 flag {prelaunch['n0_flag']}, free {prelaunch['free_kib'][0]/1024:.1f} MiB")
        with (folder/'output.log').open('w') as f:
            start_ns = time.monotonic_ns()
            start = start_ns/1e9
            workload = subprocess.Popen(argv, stdout=f, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        (folder/'start_monotonic_ns').write_text(str(start_ns))
        (folder/'workload_pid').write_text(str(workload.pid)+'\n')
        while time.monotonic()-start < 5:
            require(not INTERRUPTED and workload.poll() is None, 'workload stopped before policy startup')
            trace.sample(start)
            time.sleep(0.05)
        (cg/'cpuset.mems').write_text(released_mems+'\n')
        release = time.monotonic()-start
        (folder/'release_seconds').write_text(f'{release}\n')
        (folder/'gups_numa_maps_before_manager.txt').write_bytes(
                (Path('/proc')/str(workload.pid)/'numa_maps').read_bytes())
        if cxl == 2:
            require((cg/'cpuset.mems.effective').read_text().strip()=='0,2', 'wrong GUPS placement before tracking')
            trace.sample(start)
            before = worker_placement(folder/'gups_numa_maps_before_manager.txt',cxl)
            require(min(before)>0, f'GUPS did not occupy both node 0 and CXL before tracking: {before}')
            def poll_startup():
                require(not INTERRUPTED and workload.poll() is None, 'GUPS stopped before manager start')
                trace.sample(start)
                check_snc2_memory(anonymous_memory(cg),(cg/'cpuset.mems.effective').read_text().strip())

            recovery = reclaim_reset.before_tracking(folder, start, prelaunch, poll_startup, note)
            if recovery['attempted']:
                worker_maps_path = folder/'gups_numa_maps_before_manager.txt'
                worker_maps_path.rename(folder/'gups_numa_maps_before_recovery.txt')
                worker_maps_path.write_bytes((Path('/proc')/str(workload.pid)/'numa_maps').read_bytes())
                require(min(worker_placement(worker_maps_path,cxl))>0, 'GUPS lost a memory tier during recovery')
            poll_startup()
        manager_boundary = dict(flag=reclaim_reset.read_flag(Path('/proc/zoneinfo').read_text()),
                                elapsed_s=time.monotonic()-start)
        if cxl == 2 and manager_boundary['flag']:
            save(folder/'before_manager_flag.json',manager_boundary)
            raise RuntimeError('node 0 became unreclaimable again before manager launch')
        manager = subprocess.Popen(manager_command(mgr,parent),cwd=AE,env=dict(os.environ, CMD_GUPS_SAMPLER=sampler),
                                   stdout=log_buffer.stream,stderr=subprocess.STDOUT,start_new_session=True)
        drained = False
        manager_start = time.monotonic()-start
        save(folder/'before_manager_flag.json',manager_boundary)
        (folder/'manager_start_seconds').write_text(f'{manager_start}\n')
        (folder/'manager_pid').write_text(str(manager.pid)+'\n')
        record_placement(folder,cg,'released',released_mems,workload)
        while not process_is_held(workload):
            require(not INTERRUPTED and workload.poll() is None and manager.poll() is None,
                    'interrupted or premature workload/manager exit')
            require(time.monotonic()-start < DURATION+90, 'workload timed out')
            trace.sample(start)
            if not verified:
                verified = live_manager(manager.pid, folder, sampler)
                if verified and parent:
                    trace.writer_group = parent/'writer'
                    trace.writer_tid = json.loads((folder/'manager_placement.json').read_text())['writer_tid']
                require(verified or time.monotonic()-start < 25, 'manager startup timed out')
            time.sleep(0.1)
        require(manager.poll() is None and not INTERRUPTED, 'manager exited during measurement')
        stop_manager(manager,folder,mode,batch)
        drained = True
        done, log_buffer = log_buffer, None
        done.close()
        if cxl == 2 and 'placement_error ' in (folder/'output.log').read_text():
            (folder/'gups_numa_maps_violation.txt').write_text(trace.worker_maps())
            raise RuntimeError(f'GUPS probe detected an off-target page. See {folder}/output.log')
        trace.sample(start,force=True)
        trace.close()
        record_placement(folder,cg,'after',released_mems,workload)
        dump(folder)
        workload.send_signal(signal.SIGCONT)
        require(workload.wait(timeout=20) == 0, 'workload exit failed')
        report = verify_migration(folder,case)
        report.update(release_seconds=release, manager_start_seconds=manager_start, completed_intervals=SHIFTS)
        require(verified, 'no live manager verification')
        if cxl == 2:
            reclaim_reset.verify_recovery(folder)
        report['metrics'] = summarize(folder,case,period,report)
        save(folder/'validation.json.tmp', report)
        (folder/'validation.json.tmp').replace(folder/'validation.json')
    except BaseException as error:
        if cxl == 2:
            # Mark the failure before drain, even when drain later needs intervention.
            note(f'Stopping {case} after {error}')
            save(folder/'aborted.json',dict(error=str(error), cxl_node=cxl))
        raise
    finally:
        if trace is not None:
            trace.close()
        if manager is not None and not drained:
            if workload.poll() is None:
                workload.send_signal(signal.SIGSTOP)
            stop_manager(manager,folder,mode,batch)
            drained = True
        if drained and workload is not None and workload.poll() is None:
            violation = folder/'gups_numa_maps_violation.txt'
            if (folder/'placement_error.json').exists() and not violation.exists():
                try:
                    violation.write_text(trace.worker_maps())
                except OSError as error:
                    note(f'could not save final NUMA map: {error}')
            workload.terminate()
            workload.send_signal(signal.SIGCONT)
            workload.wait(timeout=20)
        if drained:
            if log_buffer is not None:
                log_buffer.close()
            for _ in range(50):
                try:
                    cg.rmdir()
                    break
                except OSError:
                    time.sleep(.1)
            else:
                cg.rmdir()


OPTS = Path('/proc/type2_migrate_opts')


def note(msg):
    print(datetime.now(timezone.utc).isoformat(timespec='seconds'),msg,flush=True)


def put(path,value):
    if path.read_text().strip()!=value:
        path.write_text(value+'\n')
    require(path.read_text().strip()==value,f'{path}: expected {value}')


def topology(allow_standard=False):
    require(os.geteuid()==0 and os.uname().release==RELEASE, f'requires root on {RELEASE}')
    cxl = cxl_node()
    cpus = ['0-15','16-31'] if cxl == 2 else ['0-31']
    require(check_topology()==cxl and
            [Path(f'/sys/devices/system/node/node{n}/cpulist').read_text().strip()
             for n in range(cxl)] == cpus, f'expected CPU lists {cpus} with CXL on node {cxl}')
    memmap = 'memmap=241G!4G' if cxl == 2 else 'memmap=495G!4G'
    require([v for v in Path('/proc/cmdline').read_text().split() if v.startswith('memmap=')] == [memmap],
            f'expected {memmap} as the sole memory reservation')
    manager_profile.prefix(cxl)
    require({'memory','cpuset'} <= set((CGROOT/'cgroup.subtree_control').read_text().split()),
            'missing cgroup v2 delegation')
    # The tracker, CPU frequency and staging helpers live outside this panel.
    subprocess.run(['sha256sum', '-c', '--quiet', 'SHA256SUMS'], cwd=AE/'scripts', check=True)
    subprocess.run([sys.executable, '-B', AE/'scripts/setup/common/stage-helpers.py', 'exp-10d'],check=True)
    for work, manifest in [(HERE, HERE/'SHA256SUMS'), (AE/'software', AE/'software/SHA256SUMS'),
                           (AE/'software', HERE/'pcm.sha256'),
                           (AE, AE/'build/exp-10d/binaries.sha256')]:
        require(manifest.is_file(), f'missing {manifest}, see scripts/exp-10d/README.md')
        subprocess.run(['sha256sum','-c','--quiet',manifest],check=True,cwd=work)
    require(os.access(AE/'build/exp-10d/gups64-r',os.X_OK),'build the GUPS reader first')
    if cxl == 2:
        require(b'Migration writer ready tid=' in manager_profile.MANAGER.read_bytes(),
                'rebuild the private manager with scripts/exp-10d/run.sh --build for --snc2')
        require(b'CMD_GUPS_CXL_NODE' in (AE/'build/exp-10d/gups64-r').read_bytes(),
                'rebuild GUPS with scripts/exp-10d/run.sh --build before using --snc2')
    require(DEMOTION.exists() and OPTS.is_file(), 'missing demotion or Type2 controls')
    if allow_standard:
        handoff.check_helpers()
        for tool in ('rmmod','insmod'):
            require(shutil.which(tool), f'missing {tool}')
    else:
        require(not handoff.MODULE.exists() or handoff.PROGRESS.is_file(),
                'loaded helper lacks GUPS progress counters, see scripts/exp-10d/README.md')
    require(MGLRU.is_file() and os.access(MGLRU,os.W_OK), 'MGLRU control unavailable')
    require(int(MGLRU.read_text(),0)==7, 'expected initial MGLRU mask 0x0007')
    require(not STRICT.exists() and not MOVES.exists(), 'expected original type2-ab kernel')
    require_idle_workloads()
    check_idle()
    require(bool(shutil.which('pqos')), 'missing pqos')
    require(Path('/proc/cxl_buffer_node').is_file(), 'missing CXL selector')


def signature(interval):
    return dict(period_s=interval, cxl_node=cxl_node(), topology='snc2' if cxl_node()==2 else 'snc-off',
                gups_mems='0,2' if cxl_node()==2 else '0-1', manager_memory_node=cxl_node()-1,
                writer_mems='0,2' if cxl_node()==2 else None,
                pre_manager_reclaim=reclaim_reset.RECOVERY if cxl_node()==2 else None,
                reset='node0-memory.reclaim',cooldown_s=reclaim_reset.COOLDOWN,mglru_during='0x0000', allocation="kernel-default", boot=BOOT.read_text().strip(), kernel=os.uname().release,
                cmdline=Path('/proc/cmdline').read_text().strip(),
                hashes={f:hashlib.sha256((AE/f).read_bytes()).hexdigest() for f in
                        ('scripts/SHA256SUMS','scripts/exp-10d/SHA256SUMS','software/SHA256SUMS','scripts/exp-10d/pcm.sha256','build/exp-10d/binaries.sha256')})


def output_storage(interval, integrated):
    results = Path(os.environ.get('CMD_AE_OUTPUT_DIR', AE/'results')).resolve()
    if integrated:
        base = Path(os.environ['CMD_AE_RESULTS']).resolve(strict=True)
        storage = base/'exp-10d'
        require(base.parent.parent == results and base.parent.name.startswith('rerun-')
                and re.fullmatch(r'iteration-[1-9][0-9]*', base.name)
                and storage.is_dir() and not storage.is_symlink(), 'invalid integrated GUPS path')
        return storage
    tag = 'exp-10d-snc2' if cxl_node()==2 else 'exp-10d'
    storage = results/(tag if interval==LEGACY_PERIOD else f'{tag}-{interval}s')
    require(not storage.is_symlink(), 'unexpected GUPS output symlink')
    return storage


def run_campaign(confirm, resume, campaign_record, interval, integrated=False):
    storage = output_storage(interval, integrated)
    final = cxl_node()==2 and interval==DEFAULT_PERIOD
    topology(allow_standard=final)
    os.environ['CMD_AE_TYPE2_MASK']='3'
    storage.mkdir(parents=True,exist_ok=True)
    sig=signature(interval)
    if resume:
        root=resume.resolve()
        require(root.parent==storage.resolve() and root.name.startswith('cgroup-reset-') and json.loads((root/'config.json').read_text())==sig,
                'resume requires same boot, selectors and sources')
        require(not (root/'STOP').exists(),'remove the STOP file before resuming')
        require(not (root/'exit_status').exists() or (root/'exit_status').read_text().strip()!='complete',
                'this campaign is complete')
    else:
        prefix='sweep-' if integrated else 'cgroup-reset-'
        root=Path(tempfile.mkdtemp(prefix=prefix+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-'),dir=storage))
        root.chmod(0o755)
        save(root/'config.json',sig)
        command(['numactl','--hardware'],root/'numa.txt')
        (root/'matrix.tsv').write_text(matrix(interval))
    require((root/'matrix.tsv').read_text()==matrix(interval),'matrix changed')
    if campaign_record:
        # Cooperate with the outer controller without trusting a stale latest.txt.
        with campaign_record.open('x') as record:
            record.write(str(root)+'\n')
    (root/'running').touch()
    (root/'exit_status').unlink(missing_ok=True)
    note(f'Campaign {root}')
    (storage/'latest.txt').write_text(str(root)+'\n')
    originals={p:p.read_text().strip() for p in (OPTS,)}
    results=[]
    status='failed'
    prior=MGLRU.read_text().strip()
    state=dict(original=prior, boot=sig['boot'])
    monitor=None
    cache_reset=False
    trace_path=root/'reclaim.csv'
    if trace_path.exists():
        trace_path.rename(root/f'reclaim-saved-{time.time_ns()}.csv')
    try:
        if final:
            restore = handoff.prepare(root, integrated, require_idle_workloads)
            # A resumed standalone sweep may already have loaded the private module.
            if resume and (root/'original-helper.json').exists():
                saved=json.loads((root/'original-helper.json').read_text())['restore']
                require(saved in (None,str(handoff.STANDARD),str(handoff.PRIVATE)), 'invalid original helper')
                restore=Path(saved) if saved else None
            else:
                save(root/'original-helper.json',dict(restore=str(restore) if restore else None))
        save(root/'mglru.json',state)
        note(f'Disabling MGLRU from {prior} and retaining the original allocation policy')
        put(MGLRU,sig['mglru_during'])
        state['during']=MGLRU.read_text().strip()
        save(root/'mglru.json',state)
        with trace_path.open('x') as out,(root/'reclaim.err').open('a') as err:
            monitor=subprocess.Popen([sys.executable,'-B','-u',LIB/'reclaim.py',root,sig['boot']],
                                     stdout=out,stderr=err,start_new_session=True)
        for stage,period,repeat,case in plan(interval):
            require(monitor.poll() is None,'reclaim monitor exited early')
            stage_dir=root/stage
            stage_dir.mkdir(exist_ok=True)
            mode,batch=CASES[case]
            require(not INTERRUPTED and BOOT.read_text().strip()==sig['boot'],'interrupted or boot changed')
            require(not (root/'STOP').exists(),'stop requested between cases')
            folder=stage_dir/case
            if (folder/'validation.json').exists():
                previously=json.loads((folder/'validation.json').read_text())
                require(previously['passed'] and previously['case']==case,'invalid existing case')
                if cxl_node()==2:
                    reclaim_reset.verify_recovery(folder)
                report=verify_migration(folder,case)
                report['metrics']=summarize(folder,case,period,report)
                require(report['metrics']==previously['metrics'],'results changed since checkpoint')
            else:
                require_idle_workloads()
                check_idle()
                if folder.exists():
                    folder.rename(stage_dir/(case+'.incomplete-'+str(time.time_ns())))
                attempt=stage_dir/(case+'-setup-'+str(time.time_ns()))
                setup=[sys.executable,HERE/'setup/setup_m5_dsa.py','--apply','--mode',str(mode),
                       '--batch-size',str(batch),'--platform-tuning',
                       '--log-dir',attempt]
                if confirm:
                    setup.append('--shared-reset-confirmed')
                note(f'Setup {stage}/{case} fixed -R 256 -A, kernel default allocation')
                command(setup,attempt.with_suffix('.log'))
                confirm=False
                with lock('page_mig_testing.lock'):
                    check_idle()
                    require(int(MGLRU.read_text(),0)==0,'MGLRU mask changed during setup')
                    require(Path('/proc/cxl_migrate_node').read_text().strip()=='0','wrong promotion destination')
                    if mode:
                        require(Path('/proc/cxl_buffer_node').read_text().strip()==str(cxl_node()),'wrong CXL buffer node')
                    # Graph runs leave a restricted LLC allocation. Match the
                    # full-cache reference before starting independent reclaim.
                    if final and not cache_reset:
                        command(['pqos','-s'],root/'cache-before.log')
                        try:
                            check_cache(root/'cache-before.log')
                        except ValueError:
                            command(['pqos','-R'],root/'cache-reset.log')
                        cache_reset=True
                    cache=stage_dir/(case+'-cache-allocation.txt')
                    command(['pqos','-s'],cache)
                    if final:
                        check_cache(cache)
                    note(f'Preparing independent reclaim for {stage}/{case} ({len(results)+1}/{TOTAL})')
                    with manager_cpuset(cxl_node()) as parent:
                        run_case(folder,case,period,parent)
                    report=json.loads((folder/'validation.json').read_text())
            result=dict(stage=stage,period_s=period,repeat=repeat,case=case,mode=mode,batch=batch,**report['metrics'])
            results.append(result)
            write_csv(root/'summary.csv',results)
            note(f"Validated {stage}/{case} avg {result['avg_mqps']} M/s, final two {result['final2_mqps']} M/s, "
                 f"hot at end {result['end_hot']}/{SHIFTS}, newly hot and sustained {result['new_hot_sustained']}/{SHIFTS}, "
                 f"helper pages {result['helper_pages']}")
        require(len(results)==TOTAL, 'incomplete sweep')
        require(monitor.poll() is None,'reclaim monitor exited early')
        status='complete'
    finally:
        try:
            with lock('page_mig_testing.lock'):
                require_idle_workloads()
                check_idle()
                for p,old in originals.items():
                    put(p,old)
                if status=='complete':
                    command([sys.executable, TOOLS/'check_static_m5.py','--require-idle',
                             '--mode',str(mode),'--batch-size',str(batch)],root/'final-idle.json')
        except BaseException:
            status='check-drain-and-selectors'
            raise
        finally:
            try:
                put(MGLRU,prior)
                state['after']=MGLRU.read_text().strip()
                save(root/'mglru.json',state)
                note(f'Restored MGLRU to {prior}')
            except BaseException:
                status='check-mglru-restore'
                raise
            finally:
                (root/'exit_status').write_text(status+'\n')
                (root/'running').unlink(missing_ok=True)
                if monitor is not None:
                    require(monitor.wait(timeout=15)==0,'reclaim monitor failed')
    require(status=='complete','campaign state changed')
    if final:
        try:
            require(BOOT.read_text().strip()==sig['boot'] and MGLRU.read_text().strip()==prior
                    and OPTS.read_text().strip()==originals[OPTS] and DEMOTION.read_text().strip() in ('1','true'),
                    'boot, mask, demotion or reclaim state changed')
            require(not any(list(CGROOT.glob(f'cmd-ae-{pattern}-*')) for pattern in ('recover','10d','reset')),
                    'GUPS cgroups still present')
            handoff.finish(root, restore, require_idle_workloads)
        except BaseException:
            (root/'exit_status').write_text('check-helper-restore\n')
            raise
    note(f'Complete {len(results)} validated runs under {root}')
    try:
        command([sys.executable,'-B', HERE/'plot.py',root],root/'plots.log')
        note('Wrote comparisons and figures')
    except (OSError,subprocess.CalledProcessError):
        note(f'Plotting failed. Measurements are complete. Inspect {root}/plots.log')
        raise


def main():
    p=argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
        epilog='Use run.sh --build to build local helpers or run.sh --plot SWEEP [--output-dir DIR] for offline plots.')
    action=p.add_mutually_exclusive_group()
    action.add_argument('--plan',action='store_true')
    action.add_argument('--run',action='store_true')
    action.add_argument('--check',action='store_true')
    action.add_argument('--check-campaign',action='store_true',
                        help='read-only checks for the integrated campaign and both migration helpers')
    p.add_argument('--controller-fd',type=int,help=argparse.SUPPRESS)
    p.add_argument('--shared-reset-confirmed',action='store_true')
    p.add_argument('--resume',type=Path)
    p.add_argument('--period-s', type=int, choices=PERIODS,
                   help='seconds per hotspot after warmup (default 7 on SNC-2)')
    topo=p.add_mutually_exclusive_group()
    topo.add_argument('--snc2',action='store_true',default=True,help='SNC-2, restrict GUPS to nodes 0 and 2 (default)')
    topo.add_argument('--snc-off',dest='snc2',action='store_false',help='legacy CXL node 1 profile')
    p.add_argument('--campaign-record',type=Path,help='write the selected raw sweep location to a new file')
    args=p.parse_args()
    os.environ['CMD_GUPS_CXL_NODE'] = '2' if args.snc2 else '1'
    args.period_s = args.period_s or (DEFAULT_PERIOD if args.snc2 else LEGACY_PERIOD)
    if args.controller_fd is not None and (not args.run or not args.snc2 or args.period_s!=DEFAULT_PERIOD
            or args.resume or args.shared_reset_confirmed or args.campaign_record):
        p.error('invalid controller options')
    if args.campaign_record and not args.run:
        p.error('campaign record is only available with --run')
    if args.shared_reset_confirmed and not args.run:
        p.error('reset confirmation is only for a fresh --run')
    if args.resume and (not args.run or args.shared_reset_confirmed):
        p.error('resume needs --run without reset confirmation')
    if args.check_campaign:
        with lock('hpca2027-cmd-ae.lock'):
            topology(allow_standard=True)
        return
    if not (args.run or args.check):
        print(matrix(args.period_s),end='')
        return
    if args.check:
        topology()
        os.environ['CMD_AE_TYPE2_MASK']='3'
        for mode,batch in CASES.values():
            subprocess.run([sys.executable,HERE/'setup/setup_m5_dsa.py','--dry-run','--platform-tuning',
                            '--mode',str(mode),'--batch-size',str(batch)],check=True)
        return
    for sig in (signal.SIGINT,signal.SIGTERM):
        signal.signal(sig,interrupt)
    with handoff.campaign_lock(args.controller_fd),lock('hpca2027-cmd-ae.lock'):
        run_campaign(args.shared_reset_confirmed,args.resume,args.campaign_record,args.period_s,
                     integrated=args.controller_fd is not None)


if __name__=='__main__':
    main()
