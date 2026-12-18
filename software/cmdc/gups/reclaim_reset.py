"""A bounded, temporary cgroup to exercise node 0 reclaim before each GUPS run."""
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collect import cxl_node

MIB = 1 << 20
POPULATE = 256 * MIB
RECLAIM = 128 * MIB
COOLDOWN = 30
MASK = Path('/sys/kernel/mm/lru_gen/enabled')
DEMOTE = Path('/sys/kernel/mm/numa/demotion_enabled')
CGROOT = Path('/sys/fs/cgroup')
BOOT = Path('/proc/sys/kernel/random/boot_id')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def read_flag(zone):
    flags = {int(x) for x in re.findall(r'node_unreclaimable:\s+(\d+)', zone.split('Node 1, zone')[0])}
    require(len(flags) == 1, 'inconsistent node 0 zone data')
    return flags.pop()


def host():
    zone = Path('/proc/zoneinfo').read_text()
    vm = dict(line.split() for line in Path('/proc/vmstat').read_text().splitlines())
    pid = subprocess.check_output(['pgrep', '-x', 'kswapd0'],text=True).strip()
    s = Path('/proc',pid,'stat').read_text().split()
    free = [int(re.search(r'MemFree:\s+(\d+)', Path(f'/sys/devices/system/node/node{i}/meminfo').read_text())[1]) for i in range(cxl_node()+1)]
    n0 = dict(line.split() for line in Path('/sys/devices/system/node/node0/vmstat').read_text().splitlines())
    return dict(n0_demote_direct=int(n0['pgdemote_direct']), mono_ns=time.monotonic_ns(), boot=BOOT.read_text().strip(),
                n0_flag=read_flag(zone), free_kib=free, kswapd0_state=s[2],
                kswapd0_ticks=int(s[13])+int(s[14]), mglru=MASK.read_text().strip(),
                demotion=DEMOTE.read_text().strip(), **{k:int(vm[k]) for k in
                ('oom_kill','pswpout','pgscan_kswapd','pgsteal_kswapd','pgdemote_kswapd','pgsteal_file','pageoutrun')})


def memstat(cg):
    stat = dict(line.split() for line in (cg/'memory.stat').read_text().splitlines())
    numa = next(s for s in (cg/'memory.numa_stat').read_text().splitlines() if s.startswith('file '))
    by_node = {k:int(v) for k,v in re.findall(r'N(\d+)=(\d+)',numa)}
    return dict(**{f'file{n}':v for n,v in by_node.items()},**{k:int(stat[k]) for k in
                ('file','file_dirty','file_writeback','pgscan','pgsteal','pgsteal_direct')})


def populate(cg, f):
    # A new, unlinked file on ext4. Only the child instantiates its file pages.
    code = """
import os,sys
fd = int(sys.argv[1])
block = bytes(1<<20)
for _ in range(int(sys.argv[2])):
    if os.write(fd, block) != len(block):
        raise IOError('short write')
os.fsync(fd)
"""
    subprocess.run(['bash','-ec','echo "$$" > "$1/cgroup.procs"; shift; exec "$@"',
                    'fill-cache',str(cg),'numactl','--physcpubind=0','--membind=0',
                    sys.executable,'-B','-c',code,str(f.fileno()),str(POPULATE//MIB)],
                   pass_fds=(f.fileno(),), timeout=30,check=True)
    require(os.fstat(f.fileno()).st_size == POPULATE, 'cache file size mismatch')


def reset(folder, note):
    cg = CGROOT/f'cmd-ae-reset-{os.getpid()}-{time.monotonic_ns()}'
    audit = dict(cgroup=cg.name, populate_bytes=POPULATE, request_bytes=RECLAIM,
                 before=host(), removed=False, passed=False)
    def record():
        (folder/'reset.json').write_text(json.dumps(audit,indent=2)+'\n')
    record()
    pre = audit['before']
    require(int(pre['mglru'],0)==0 and pre['demotion'] in ('true','1'), 'check reclaim policy')
    require(pre['free_kib'][0] > 1024*1024, 'node 0 has too little spare memory for reset')
    cg.mkdir()
    try:
        (cg/'cpuset.cpus').write_text('0\n')
        (cg/'cpuset.mems').write_text('0\n')
        (cg/'memory.max').write_text(str(512*MIB)+'\n')
        audit['effective_mems']=(cg/'cpuset.mems.effective').read_text().strip()
        require(audit['effective_mems']=='0', 'reset must use only node 0')
        with tempfile.TemporaryFile(dir=folder) as f:
            populate(cg, f)
            os.sync()  # also flush any incidental metadata charged to this cgroup
            for _ in range(30):
                a = audit['filled'] = memstat(cg)
                if a['file0']-a['file_dirty']-a['file_writeback']>=254*MIB:
                    break
                time.sleep(.1)
            require(a['file0']-a['file_dirty']-a['file_writeback']>=254*MIB and
                    sum(a[f'file{n}'] for n in range(1,cxl_node()+1)) < MIB,
                    'need 254 MiB of clean node 0 cache')
            audit['at_request']=host()
            (cg/'memory.reclaim').write_text(str(RECLAIM)+' swappiness=0\n')
            # Per-CPU counters may lag a successful write. Allow up to four
            # two-second memcg flush periods without issuing more reclaim.
            for _ in range(80):
                b = audit['reclaimed'] = memstat(cg)
                if a['file0']-b['file0'] >= 32*MIB and (b['pgsteal']-a['pgsteal'])*4096>=RECLAIM:
                    break
                time.sleep(.1)
            audit['file0_reduction']=a['file0']-b['file0']
            audit['after_request']=host()
            # The same page may first be demoted to CXL and then evicted there.
            # The 128 MiB request counts both steps, so also check net N0 progress.
            audit['pgsteal_bytes']=(b['pgsteal']-a['pgsteal'])*4096
            require(audit['file0_reduction'] >= 32*MIB and audit['pgsteal_bytes']>=RECLAIM,
                    'no verified reclaim from the node 0 temporary cgroup')
            require(audit['after_request']['n0_flag']==0, 'node 0 is still marked unreclaimable')
    finally:
        try:
            cg.rmdir()
            audit['removed'] = True
        finally:
            audit['after_cleanup']=host()
            record()
    require(audit['after_cleanup']['n0_flag']==0,'node 0 failed after cgroup cleanup')
    audit['passed']=True
    record()
    note(f"{cg.name} reclaimed {audit['pgsteal_bytes']/MIB:.2f} MiB, node 0 cache fell by {audit['file0_reduction']/MIB:.2f} MiB, "
         f"node_unreclaimable {audit['at_request']['n0_flag']} -> {audit['after_request']['n0_flag']}")
    return audit


def settle(folder, note, interrupted):
    note(f'Waiting {COOLDOWN} s after the cache drop, then checking node 0')
    start = time.monotonic()
    rows=[]
    with (folder/'cooldown.jsonl').open('x',buffering=1) as f:
        for second in range(COOLDOWN+1):
            time.sleep(max(0, start+second-time.monotonic()))
            require(not interrupted() and not (folder.parents[1]/'STOP').exists(), 'interrupted during cooldown')
            row = host()
            row['elapsed_s']=time.monotonic()-start
            rows.append(row)
            f.write(json.dumps(row)+'\n')
            require(row['n0_flag']==0 and int(row['mglru'],0)==0 and row['demotion'] in ('true','1'),
                    'unexpected node 0 or policy state during cooldown')
    last=rows[-6:]
    require(last[-1]['kswapd0_state']=='S' and last[-1]['kswapd0_ticks']==last[0]['kswapd0_ticks'],
            'kswapd0 is busy after settling')
    require(all(r['oom_kill']==rows[0]['oom_kill'] and r['pswpout']==rows[0]['pswpout'] for r in rows),
            'unexpected swap or OOM activity')
    free = [r['free_kib'][0] for r in last]
    require(max(free)-min(free) < 128*1024 and min(free) > 6*1024*1024, 'node 0 memory did not settle')
    other = list(folder.parents[1].glob('p*/*/prelaunch.json'))
    for file in other:
        if not (file.parent/'validation.json').exists():
            continue
        prior=json.loads(file.read_text())['free_kib'][0]
        require(abs(prior-free[-1]) <= 256*1024, 'node 0 starting memory differs by over 256 MiB')
    note(f"Settled with {free[-1]/1024:.1f} MiB free on node 0, kswapd0 idle, node_unreclaimable 0")


# A full 256 MiB reset no longer fits once GUPS has allocated its array.
# Limit both the allocation and the reclaim target to the scratch cgroup.
RECOVERY = 'node0-file-cache-guard-v1'
SMALL_CACHE = 8*MIB
SMALL_REQUEST = 2*MIB


def room_for_cache(zone):
    normal = zone.split('Node 0, zone', 1)[1].split('Node 1, zone', 1)[0]
    normal = re.split(r'zone\s+Normal\s*\n', normal, maxsplit=1)[1].split('Node ',1)[0]
    free = int(re.search(r'pages free\s+(\d+)', normal)[1])
    low = int(re.search(r'\blow\s+(\d+)', normal)[1])
    return (free-low) * os.sysconf('SC_PAGE_SIZE')


def reclaim_small(folder, audit, poll):
    """Request direct reclaim on a new node 0 file without touching GUPS's cgroup."""
    spare = room_for_cache(Path('/proc/zoneinfo').read_text())
    audit['above_low_bytes'] = spare
    require(spare >= SMALL_CACHE + 4*MIB, 'too little node 0 headroom for bounded reclaim')
    cg = CGROOT/f'cmd-ae-recover-{os.getpid()}-{time.monotonic_ns()}'
    audit.update(cgroup=cg.name,populate_bytes=SMALL_CACHE,request_bytes=SMALL_REQUEST,removed=False)
    cg.mkdir()
    try:
        (cg/'cpuset.cpus').write_text('0\n')
        (cg/'cpuset.mems').write_text('0\n')
        (cg/'memory.max').write_text(str(32*MIB)+'\n')
        # Protect this tiny cache from background demotion while we prepare it.
        # The kernel ignores memory.min for the explicit target of memory.reclaim.
        (cg/'memory.min').write_text(str(SMALL_CACHE+4*MIB)+'\n')
        audit['scratch_min_bytes']=int((cg/'memory.min').read_text())
        require(audit['scratch_min_bytes']==SMALL_CACHE+4*MIB, 'wrong scratch protection')
        require((cg/'cpuset.mems.effective').read_text().strip()=='0', 'wrong recovery cpuset')
        with tempfile.TemporaryFile(dir=folder) as f:
            # A small native writer avoids starting a Python interpreter on a full node.
            subprocess.run(['bash','-ec','echo "$$" > "$1/cgroup.procs"; shift; exec "$@"',
                            'recovery',str(cg),'numactl','--physcpubind=0','--membind=0',
                            'dd','if=/dev/zero','bs=256K',f'count={SMALL_CACHE//262144}',
                            'conv=fsync','status=none'],stdout=f,timeout=2,check=True)
            require(os.fstat(f.fileno()).st_size==SMALL_CACHE, 'incomplete temporary cache')
            # dd finished fsync on the private file. Small per-CPU writeback counters
            # can stay stale even after it returns, so use the actual residency here.
            os.fsync(f.fileno())
            audit['fsynced']=True
            poll()
            a = audit['filled'] = memstat(cg)
            require(a['file0'] >= SMALL_CACHE-MIB and a['file1']+a['file2']<MIB,
                    'expected at least 7 MiB of node 0 scratch file cache')
            (cg/'memory.reclaim').write_text(f'{SMALL_REQUEST} swappiness=0\n')
            for _ in range(160):
                poll()
                b = audit['reclaimed'] = memstat(cg)
                audit['file0_reduction']=a['file0']-b['file0']
                audit['pgsteal_bytes']=(b['pgsteal']-a['pgsteal'])*os.sysconf('SC_PAGE_SIZE')
                if audit['file0_reduction'] >= MIB and audit['pgsteal_bytes'] >= SMALL_REQUEST:
                    break
                time.sleep(.025)
            require(audit['file0_reduction'] >= MIB and audit['pgsteal_bytes'] >= SMALL_REQUEST,
                    'no verified node 0 reclaim from recovery cgroup')
    finally:
        cg.rmdir()
        audit['removed']=True


def before_tracking(folder, start, prelaunch, poll, note):
    """Check every SNC-2 case. One bounded attempt is allowed only when flagged."""
    audit = dict(policy=RECOVERY,passed=False,attempted=False)
    try:
        poll()
        def snapshot():
            state = host()
            require(state['boot']==prelaunch['boot'] and int(state['mglru'],0)==0 and
                    state['demotion'] in ('true','1'), 'reclaim state changed before tracking')
            require(all(state[k]==prelaunch[k] for k in ('pswpout','oom_kill')),
                    'swap-out or OOM during GUPS startup')
            return state

        before = audit['before'] = snapshot()
        audit['check_s'] = time.monotonic()-start
        if before['n0_flag']:
            note('Node 0 became unreclaimable after GUPS launch. Requesting 2 MiB from a fresh 8 MiB scratch file.')
            audit['attempted']=True
            reclaim_small(folder,audit,poll)
            for _ in range(5):
                time.sleep(.05)
                poll()
            audit['after'] = snapshot()
        else:
            audit['after'] = before
        require(audit['after']['n0_flag']==0, 'node 0 still unreclaimable after recovery')
        audit['passed']=True
        if audit['attempted']:
            note(f"Bounded reclaim cleared node 0 flag, {audit['pgsteal_bytes']/MIB:.2f} MiB reclaimed")
        else:
            note('Node 0 reclaim flag clear after GUPS allocation, no recovery needed')
        return audit
    except Exception as error:
        audit['error']=str(error)
        raise
    finally:
        audit['finish_s']=time.monotonic()-start
        (folder/'recovery.json').write_text(json.dumps(audit,indent=2)+'\n')


def verify_recovery(folder):
    """Validate the saved gate and the final flag sampled immediately before exec."""
    audit=json.loads((folder/'recovery.json').read_text())
    gate=json.loads((folder/'before_manager_flag.json').read_text())
    require(audit['policy']==RECOVERY and audit['passed'] and gate['flag']==0 and
            5 <= audit['check_s'] <= audit['finish_s'] <= gate['elapsed_s'] and
            audit['after']['n0_flag']==0 and audit['before']['n0_flag']==int(audit['attempted']),
            'invalid pre-manager reclaim check')
    if audit['attempted']:
        require(audit['removed'] and audit['fsynced'] and audit['file0_reduction']>=MIB and
                audit['pgsteal_bytes']>=SMALL_REQUEST and audit['request_bytes']==SMALL_REQUEST and
                audit['populate_bytes']==SMALL_CACHE, 'missing pre-manager reclaim evidence')
