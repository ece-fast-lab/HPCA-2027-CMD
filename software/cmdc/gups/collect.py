"""Decode GUPS samples and paired residency probes from the fixed-rate variant."""
import csv
import os
import math
from pathlib import Path
import re

CASES = {'ucr-1':(0,1), 'ucr-512':(0,512), 'type2-both-opt-512':(82,512)}
DEFAULT_PERIOD = 7
LEGACY_PERIOD = 11
PERIODS = (DEFAULT_PERIOD, 8, LEGACY_PERIOD)
WARMUP = 30
SHIFTS = 14
REPEATS = 2
TOTAL = REPEATS * len(CASES)
ARGS = '-a 512 -s 1 -l 5 -R 256 -A'.split()
GIB_PAGES = 1 << 18
LIMIT = 900_000_000

def cxl_node():
    # The launcher sets this explicitly before preflight and every subprocess.
    node = int(os.environ.get('CMD_GUPS_CXL_NODE', '2'))
    if node not in (1, 2):
        raise ValueError('expected CXL node 1 or 2')
    return node


def duration(period):
    return WARMUP + SHIFTS*period

def plan(period=DEFAULT_PERIOD):
    require(period in PERIODS, "unsupported shift period")
    # Keep the same order as the 14-second cgroup sweep.
    names = list(CASES)[::-1]
    for r in range(REPEATS):
        for name in names[r:]+names[:r]:
            yield (f'p{period:02d}-r{r+1}',period,r+1,name)

def require(valid, message):
    if not valid:
        raise ValueError(message)

def check_cache(path):
    text = path.read_text()
    classes = re.findall(r'Core (\d+), L2ID \d+, L3ID \d+ => COS(\d+)', text)
    require(re.findall(r'L3CA COS0 => MASK (0x[0-9a-fA-F]+)', text)==['0x7fff']
            and sorted((int(n), int(c)) for n,c in classes)==[(n,0) for n in range(32)],
            f'GUPS needs the full LLC and all cores in COS0, inspect {path}')


def write_csv(path, data):
    tmp = path.with_suffix('.csv.tmp')
    with tmp.open('w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(data[0]))
        w.writeheader()
        w.writerows(data)
    tmp.replace(path)

def parse(text, period):
    require(period in PERIODS, 'unsupported shift period')
    lines = iter(text.splitlines())
    def match(regex):
        line = next(lines, None)
        m = re.fullmatch(regex, line or '')
        require(m, f'unexpected workload output {line!r} for {regex}')
        return tuple(map(int, m.groups()))
    seq, probes, boundaries = [], [], {}
    def probe(i,region,incoming):
        t,z,a,b,u,err,cost,mono = match(r'probe=(\d+) region=(\d+) dram=(\d+) cxl=(\d+) unknown=(\d+) errno=(\d+) cost_ns=(\d+) mono_ns=(\d+)')
        require((t,z)==(i,region) and a+b+u==4096 and err==0 and a+b>=4055,
                f'bad probe at {t} region {z}, errno {err}, unknown {u}')
        require(not probes or mono>probes[-1]['mono_ns'], 'non-monotonic probes')
        row=dict(sample=i,region=z,incoming=int(incoming),dram=a,cxl=b,unknown=u,
                 dram_pct=round(a*100/(a+b),5),cost_ns=cost,mono_ns=mono)
        probes.append(row)
        return row
    region = 1
    for i in range(1,duration(period)+1):
        t,count,ns = match(r'sample=(\d+) reads=(\d+) elapsed_ns=(\d+)')
        require(t==i and 500_000_000 < ns < 1_500_000_000,'bad sample time or index')
        pos = i-WARMUP
        phase = (pos-1)//period+1 if pos>0 else 0
        age = (pos-1)%period+1 if pos>0 else 0
        after = probe(i,region,False) if pos>=0 else None
        seq.append(dict(sample=i,shift=phase,age=age,region=region,reads=count,ns=ns,
                        qps=round(count * 1e9/ns,3),dram_pct=after['dram_pct'] if after else ''))
        if pos>=0 and i<duration(period) and pos%period==0:
            region=3-region
            boundaries[i]=probe(i,region,True)
            match('moved hotset')
    total, = match(r'total op count: (\d+)')
    require(total==sum(r['reads'] for r in seq),'bad GUPS total')
    ops = next(lines,'')
    require(re.fullmatch(r'ops: [0-9.]+',ops) and math.isclose(float(ops[5:]),total/len(seq),abs_tol=1e-5)
            and next(lines,None) is None, 'bad GUPS footer')
    require(len(boundaries)==SHIFTS,'missing shift')
    return seq, probes, boundaries

def rate(seq):
    return sum(r['reads'] for r in seq)*1000/sum(r['ns'] for r in seq)

def measurements(text,period,trace):
    seq, probes, starts = parse(text,period)
    intervals = []
    def near(t):
        row = min(trace,key=lambda r: abs(float(r['elapsed_s'])-t))
        require(abs(float(row['elapsed_s'])-t)<1.2, 'missing counter near boundary')
        return row
    for shift,(i,entry) in enumerate(starts.items(),1):
        w = seq[i:i+period]
        peak = max(w,key=lambda q:q['qps'])
        require(peak['qps']>0 and entry['region']==w[0]['region']==w[-1]['region'],'empty or wrong region')
        a, b = near(i), near(i+period)
        def delta(key):
            return int(b[key])-int(a[key])
        first = next((r['age'] for r in w if r['qps']>=LIMIT),None)
        resident = next((r['age'] for r in w if r['dram_pct']>=90),None)
        start, end = entry['dram_pct'], w[-1]['dram_pct']
        sustained = all(r['qps']>=LIMIT for r in w[-2:])
        intervals.append(dict(shift=shift, switch_s=i, region=entry['region'],
            avg_mqps=round(rate(w),4), final2_mqps=round(rate(w[-2:]),4),
            peak_mqps=round(peak['qps']/1e6,4),peak_second=peak['age'],
            first_900m=first, first_90pct=0 if start>=90 else resident,
            start_dram_pct=start,end_dram_pct=end,change_pp=round(end-start,5),
            helper_pages=delta('helper_pages'), submitted=delta('submitted_pages'),
            demotions_system=delta('node0_demoted_system'), helper_ns=delta('helper_ns'),
            already_hot=int(start>=90),end_hot=int(end>=90),new_hot=int(start<90<=end),
            sustained=int(sustained),new_hot_sustained=int(start<90<=end and sustained)))
    measured=seq[WARMUP:]
    last=[x for x in measured if x['age']>period-2]
    stats=dict(avg_mqps=round(rate(measured),4),final2_mqps=round(rate(last),4),
               shifts=len(intervals),recovered=sum(bool(w['first_900m']) for w in intervals),
               start_dram_pct=round(sum(w['start_dram_pct'] for w in intervals)/SHIFTS,4),
               end_dram_pct=round(sum(w['end_dram_pct'] for w in intervals)/SHIFTS,4),
               probe_max_us=round(max(p['cost_ns'] for p in probes)/1e3,3),
               probe_mean_us=round(sum(p['cost_ns'] for p in probes)/len(probes)/1e3,3),
               unknown_probes=sum(p['unknown'] for p in probes))
    for key in ('already_hot','end_hot','new_hot','sustained','new_hot_sustained'):
        stats[key]=sum(w[key] for w in intervals)
    return seq,probes,intervals,stats
