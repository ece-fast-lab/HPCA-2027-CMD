"""Counter sampling and offline analysis for the SPR4 GUPS comparison."""
import csv
import json
import re
import time
from pathlib import Path
from statistics import mean
from reclaim_reset import read_flag
from collect import cxl_node, ARGS, duration, measurements, write_csv

MGLRU = Path('/sys/kernel/mm/lru_gen/enabled')
STRICT = Path('/sys/module/paddr/parameters/m5_strict_target')
MOVES = Path('/sys/module/migrate/parameters/m5_moves')
COUNTERS = Path('/proc/cxl_migrate_progress')
BOOT = Path('/proc/sys/kernel/random/boot_id')
RECOVERY_QPS = 900_000_000
GIB_PAGES = 1 << 18
NODE0 = Path('/sys/devices/system/node/node0/vmstat')
KEYS = ('node0_demoted_system',)

def reclaim_demotions():
    # Per-node Linux VM statistics include all tasks, independent of the M5 helper.
    stats = dict(line.split() for line in NODE0.read_text().splitlines())
    return dict(node0_demoted_system=sum(int(stats['pgdemote_'+k]) for k in ('kswapd','direct','khugepaged')))


HELPER = ('calls', 'submitted_pages', 'helper_pages', 'helper_ns')


def check(test, message):
    if not test:
        raise ValueError(message)


def read_totals(path, fields):
    values = list(map(int, path.read_text().split()))
    check(len(values) == len(fields), str(path))
    return dict(zip(fields, values))


def count_worker_pages(text, cxl, complete=True):
    # Worker VMAs are 196,608 pages or merged multiples. File-backed library
    # pages and the separate manager's own pages are outside this allocation.
    counts = [0,0]
    for line in text.splitlines():
        if not re.search(r'\banon=[1-9]\d{5,}\b', line) or ' file=' in line:
            continue
        for node, pages in re.findall(r'\bN(\d+)=(\d+)', line):
            node, pages = int(node), int(pages)
            check(not pages or node in (0,cxl), f'GUPS worker data escaped to node {node} ({pages} pages)')
            counts[int(node==cxl)] += pages
    if complete:
        check(sum(counts) == 12*GIB_PAGES, f'incomplete 12 GiB GUPS worker maps: {counts}')
    else:
        # In-flight migration entries can be absent from a live page table walk.
        check(sum(counts)>0, 'missing live GUPS worker maps')
    return counts


def worker_placement(path, cxl=None):
    return count_worker_pages(path.read_text(), cxl if cxl is not None else cxl_node())


def anonymous_memory(cg):
    anon = next(s for s in (cg/'memory.numa_stat').read_text().splitlines() if s.startswith('anon '))
    return {int(n):int(size) for n,size in re.findall(r'N(\d+)=(\d+)', anon)}


def check_snc2_memory(mem, allowed):
    check(allowed=='0,2', f'GUPS effective memory nodes changed to {allowed}')
    check({0,1,2} <= mem.keys(), f'incomplete GUPS NUMA statistics: {mem}')
    check(all(node in (0,2) or size==0 for node,size in mem.items()),
          f'GUPS anonymous memory escaped the 0,2 mask: {mem}')


def writer_state(group):
    return dict(writer_tids=(group/'cgroup.threads').read_text().split(),
                writer_mems=(group/'cpuset.mems.effective').read_text().strip(),
                writer_cpus=(group/'cpuset.cpus.effective').read_text().strip())


def check_writer(state, tid):
    check(state['writer_tids']==[tid] and state['writer_mems']=='0,2' and
          state['writer_cpus']=='31', f'unexpected migration writer placement: {state}')


def validate_writer(report, command, log):
    tid = report['writer_tid']
    group = command['manager_cgroup']
    check(command['writer_mems']=='0,2' and re.fullmatch(r'/sys/fs/cgroup/cmd-ae-10d-manager-\d+', group)
          and report['writer_group']=='0::/'+Path(group).name+'/writer',
          'unexpected migration writer cgroup')
    marker = r'Migration writer ready tid=(\d+) cpu=31 mems=0,2'
    check('Tracker enabled:' in log and re.findall(marker,log)==[tid] and
          re.findall(marker,log.split('Tracker enabled:',1)[0])==[tid],
          'expected one migration writer before tracker startup')
    check_writer(report,tid)
    leader = str(report['pid'])
    cpus = report['thread_cpus']
    check(tid!=leader and tid in cpus and leader in cpus and set(cpus.values())=={'31'} and
          report['thread_mems']=={t:('0,2' if t==tid else '0-2') for t in cpus} and
          report['memory']=={'heap':'bind:1','stack':'bind:1'}, 'unexpected manager or worker placement')


class Progress:
    def __init__(self, folder, cg, period):
        self.period = period
        self.folder, self.cg = folder, cg
        self.base = reclaim_demotions()
        self.rows = []
        self.next_sample = 1
        self.cxl = cxl_node()
        self.next_maps = 10
        self.writer_group = self.writer_tid = None
        self.file = (folder/'progress.csv').open('x', buffering=1, newline='')

    def sample(self, start, force=False):
        if not force and time.monotonic() - start < self.next_sample:
            return
        values = read_totals(COUNTERS, HELPER)
        moves = reclaim_demotions()
        mem = anonymous_memory(self.cg)
        elapsed = time.monotonic() - start
        self.next_sample = int(elapsed) + 1
        row = dict(elapsed_s=round(elapsed,6), **values,
                   **{k:moves[k]-self.base[k] for k in KEYS},
                   anon_dram_bytes=mem.get(0,0),anon_cxl_bytes=mem.get(self.cxl,0),
                   mglru=MGLRU.read_text().strip(),
                   n0_flag=read_flag(Path('/proc/zoneinfo').read_text()),
                   flag_elapsed_s=round(time.monotonic()-start,6))
        if self.cxl == 2:
            allowed = (self.cg/'cpuset.mems.effective').read_text().strip()
            row.update(anon_node1_bytes=mem.get(1), allowed_mems=allowed, worker_pages_0='', worker_pages_2='')
            maps = None
            try:
                check_snc2_memory(mem,allowed)
                if self.writer_group is not None and not force:
                    check_writer(writer_state(self.writer_group), self.writer_tid)
                check(int(row['mglru'],0)==0, 'MGLRU changed during GUPS')
                check(Path('/sys/kernel/mm/numa/demotion_enabled').read_text().strip() in ('true','1'),
                      'demotion disabled during GUPS')
                if elapsed >= self.next_maps or force:
                    # One full walk per interval, away from the shift boundary.
                    maps = self.worker_maps()
                    counts = count_worker_pages(maps, self.cxl, complete=force)
                    row.update(worker_pages_0=counts[0],worker_pages_2=counts[1])
                    self.next_maps += self.period
            except Exception as error:
                (self.folder/'placement_error.json').write_text(json.dumps(
                    dict(row, error=str(error), anon=mem), indent=2)+'\n')
                # Stop the workload and drain the manager before any extra map walk.
                if maps is not None:
                    (self.folder/'gups_numa_maps_violation.txt').write_text(maps)
                raise
        if not self.rows:
            self.writer = csv.DictWriter(self.file, fieldnames=row)
            self.writer.writeheader()
        self.rows.append(row)
        self.writer.writerow(row)

    def worker_maps(self):
        pid = (self.folder/'workload_pid').read_text().strip()
        return (Path('/proc')/pid/'numa_maps').read_text()

    def close(self):
        self.file.close()


def live_manager(pid, folder, sampler):
    proc = Path('/proc')/str(pid)
    log = (folder/'manager.log').read_text()
    if 'Tracker enabled:' not in log:
        return False
    cxl = cxl_node()
    binding = f'bind:{cxl-1}'
    check(f'M5 mode=MMIO migration=enabled policy=fixed source_node={cxl} target_node=0 accumulate=512 sleep_ms=1 history=5 traffic_rate=256' in log and
          f'GUPS sampler={sampler} sample_node={2 if sampler=="legacy" else cxl} detected_cxl={cxl}' in log and
          'Tracker enabled: CSR8=0x80000100' in log, 'unexpected manager mode or sampling selection')
    threads, thread_mems = {}, {}
    for status in (proc/'task').glob('*/status'):
        try:
            data = status.read_text()
        except FileNotFoundError:
            continue
        threads[status.parent.name] = re.search(r'Cpus_allowed_list:\s+(\S+)', data)[1]
        thread_mems[status.parent.name] = re.search(r'Mems_allowed_list:\s+(\S+)', data)[1]
    memory = {parts[2]:parts[1] for line in (proc/'numa_maps').read_text().splitlines()
              if len(parts:=line.split()) > 2 and parts[2] in ('heap','stack')}
    locked_kib = int(re.search(r'VmLck:\s+(\d+)',(proc/'status').read_text())[1])
    check(locked_kib >= 1024 and 'Manager reserve ready:' in log, 'manager memory reserve missing')
    (folder/'manager_numa_maps_start.txt').write_bytes((proc/'numa_maps').read_bytes())
    report = dict(pid=pid, thread_cpus=threads, memory=memory, locked_kib=locked_kib, sampler=sampler,
                  argv=(proc/'cmdline').read_bytes().decode().rstrip('\0').split('\0'))
    if cxl == 2:
        command = json.loads((folder/'commands.json').read_text())
        group = Path(command['manager_cgroup'])/'writer'
        state = writer_state(group)
        check(len(state['writer_tids'])==1, f'expected one migration thread: {state}')
        tid, = state['writer_tids']
        report.update(state, writer_tid=tid, thread_mems=thread_mems,
                      writer_group=(proc/'task'/tid/'cgroup').read_text().strip())
        validate_writer(report, command, log)
    (folder/'manager_placement.json').write_text(json.dumps(report,indent=2)+'\n')
    check(report['argv'][1:]==ARGS and str(pid) in threads and set(threads.values()) == {'31'} and
          memory == {'heap':binding,'stack':binding}, f'check manager placement at {folder}')
    return True


def summarize(d, case, period, report):
    DURATION = duration(period)
    placement = json.loads((d/'manager_placement.json').read_text())
    argv = placement['argv']
    cmd = json.loads((d/'commands.json').read_text())
    if cmd.get('cxl_node')==2:
        validate_writer(placement,cmd,(d/'manager.log').read_text())
    check(argv[1:]==ARGS and argv==cmd['manager'][4:] and cmd['workload'][-3:]==['16','move',str(period)]
          and cmd['duration_s']==DURATION and cmd['allocation']=='kernel-default', 'wrong commands')
    with (d/'progress.csv').open() as f:
        trace = list(csv.DictReader(f))
    seq, probes, intervals, result = measurements((d/'output.log').read_text(),period,trace)
    write_csv(d/'throughput.csv',seq)
    write_csv(d/'residency.csv',probes)
    write_csv(d/'recovery.csv', intervals)
    start_ns = int((d/'start_monotonic_ns').read_text())
    events = []
    for t,per,updates,dram,cxl,mmio in re.findall(
            r'GUPS_sample mono_ns=(\d+) period=(\d+) updates=(\d+) dram_active_mib=(\d+) cxl_active_mib=(\d+) mmio=(\d+)',
            (d/'manager.log').read_text()):
        events.append(dict(elapsed_s=round((int(t)-start_ns)/1e9,6),period=int(per),updates=int(updates),
                           dram_active_mib=int(dram),cxl_active_mib=int(cxl),mmio_pfns=int(mmio)))
    check(events and len(events) >= DURATION-30,'missing manager sampler trace')
    write_csv(d/'sampling.csv',events)
    check(all(e['period']==256 and e['updates']==0 for e in events) and events[-1]['mmio_pfns']>0,
          'sampling changed or no MMIO activity')
    check(events[0]['elapsed_s']<25 and events[-1]['elapsed_s']>=DURATION-5, 'incomplete tracker trace')
    check(all(int(r['mglru'],0)==0 for r in trace), 'MGLRU unexpectedly active')
    check(len(trace) >= DURATION-3, 'incomplete counter trace')
    end = {k:int(trace[-1][k]) for k in KEYS+HELPER}
    helper = re.findall(r'\bmigration calls=(\d+) bytes=(\d+) ns=(\d+)', (d/'log_time.txt').read_text())
    check(tuple(map(int,helper[0])) == (end['calls'],end['helper_pages']*4096,end['helper_ns']),
          'progress disagrees with drained helper')
    check(end['helper_pages']==report['successful_pages']>0,'helper totals disagree')
    cxl = cmd.get('cxl_node', 1)
    if cxl == 2:
        check(all(int(r['anon_node1_bytes'])==0 and r['allowed_mems']=='0,2' for r in trace),
              'GUPS escaped during the SNC-2 run')
    before = worker_placement(d/'gups_numa_maps_before_manager.txt',cxl)
    after = worker_placement(d/'gups_numa_maps_after.txt',cxl)
    check(min(before)>0, 'GUPS did not occupy both nodes at launch')
    result.update(end,
        start_dram_gib=round(before[0]/GIB_PAGES,3), end_dram_gib=round(after[0]/GIB_PAGES,3),
        period_min=min(v['period'] for v in events),period_max=max(v['period'] for v in events),
        adaptive_updates=events[-1]['updates'], helper_us_per_success=round(end['helper_ns']/end['helper_pages']/1e3,4),
        copy_errors=report['copy_delta']['copy_errors'])
    return result
