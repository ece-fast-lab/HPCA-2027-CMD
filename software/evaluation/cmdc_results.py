"""Validate, aggregate and draw the six CMD-C experiment results offline."""
import csv
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
from statistics import mean
import subprocess
import sys
import tempfile

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.ticker import MaxNLocator, StrMethodFormatter

AE = Path(__file__).resolve().parents[2]
HERE = AE / 'scripts'
TABLES = {
    'exp-9': ('faults.csv','latency.csv'),
    'exp-10a': ('p99_99.csv',),
    'exp-10b': ('p99_99.csv',),
    'exp-10c': ('migration_per_page.csv',),
    'exp-10d': ('summary.csv','peak_qps.csv','per_second.csv'),
    'exp-11': ('summary.csv','pooled.csv'),
}
WORK = ('au','cu')
DATABASES = {'redis':'Redis', 'memcached':'Memcached', 'tarantool':'Tarantool'}
SCHEMES = ('ucr-1','ucr-512','type2-both-opt-512')
LABELS = ('UCR-1','UCR-512','CMD-C 512')
BATCH = ('64','256','512')
INK, SUB = '#152e42', '#4d6476'
RUST, BLUE, GREEN = '#b85422', '#235691', '#00816c'
PALETTE = (RUST,BLUE,GREEN)


def read(path):
    with path.open(newline='') as f:
        return list(csv.DictReader(f))


def write(path, rows):
    with path.open('w', newline='') as f:
        out = csv.DictWriter(f, fieldnames=list(rows[0]))
        out.writeheader()
        out.writerows(rows)


def inputs(exp, sweep, folder, snc2):
    folder.mkdir()
    for name in ('matrix.tsv','completed.tsv','config.json','kernel-release.txt','boot_cmdline.txt'):
        if (sweep/name).is_file():
            shutil.copyfile(sweep/name,folder/name)
    for name in TABLES[exp]:
        if name not in ('pooled.csv','peak_qps.csv','per_second.csv'):
            shutil.copyfile(sweep/name,folder/name)
    if exp == 'exp-11':
        subprocess.run([sys.executable,'-B', AE/'software/cmdc/testing_scripts/test_page_mig/pooled.py',sweep,folder/'pooled.csv'],check=True)
    if exp == 'exp-10d':
        cfg=json.loads((sweep/'config.json').read_text())
        if cfg.get('cxl_node',1) != (2 if snc2 else 1):
            raise ValueError('GUPS capture and selected topology disagree. Check the capture topology.')
        subprocess.run([sys.executable,'-B', HERE/exp/'plot.py',sweep,'--output-dir',folder],check=True)
    # Keep the original logs in place. The link also works when the artifact moves.
    (folder/'raw').symlink_to(os.path.relpath(sweep, folder), target_is_directory=True)
    return {name:read(folder/name) for name in TABLES[exp]}


def reduce_runs(rows, keys, field, iterations):
    groups=defaultdict(dict)
    for r in rows:
        k=tuple(r[c] for c in keys)
        value = r[field]
        if field=='mean_wait_us' and int(r['completed_waits'])==0:
            value=None
        else:
            value=float(value)
            if not math.isfinite(value) or value<0:
                raise ValueError(f'Invalid {field} for {k}')
        number=r['iteration']
        if number in groups[k]:
            raise ValueError(f'Duplicate {field} at {k} in iteration {number}')
        groups[k][number]=value
    values={}
    for k, samples in groups.items():
        if set(samples)!=set(range(1,iterations+1)):
            raise ValueError(f'Missing iterations for {field} at {k}')
        defined=[value for value in samples.values() if value is not None]
        values[k]=mean(defined) if defined else None
    return values


def bars(ax, title, groups, series, colors):
    ax.set_title(title, loc='left', fontsize=12, color=INK, fontweight='bold', pad=13)
    width=.82/len(series)
    for i,(tick, _, vals) in enumerate(groups):
        for j,value in enumerate(vals):
            x=i+(j-(len(series)-1)/2)*width
            if value is None:
                ax.text(x,.01,'n/a',transform=ax.get_xaxis_transform(),rotation=90,
                        fontsize=8,ha='center',va='bottom',color=SUB)
            else:
                ax.bar(x,value,width*.9,color=colors[j],zorder=3)
    ax.set_xticks(range(len(groups)),[g[0] for g in groups])
    ax.set_xlim(-.55,len(groups)-.45)
    for label in dict.fromkeys(g[1] for g in groups if g[1]):
        indices=[i for i,g in enumerate(groups) if g[1]==label]
        ax.text(mean(indices),-.145,label,ha='center',va='top',
                transform=ax.get_xaxis_transform(),color=SUB,size=10)
        if indices[-1]!=len(groups)-1:
            ax.axvline(indices[-1]+.5,color='#d7e2e8',lw=.9)
    ax.set_ylim(bottom=0, top=max(1,ax.get_ylim()[1]*1.04))
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
    ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.1f}' if ax.get_ylim()[1]<20 else '{x:,.0f}'))


def style(ax):
    ax.tick_params(length=0,pad=7,colors=SUB,labelsize=10)
    ax.set_axisbelow(True)
    ax.grid(axis='y',color='#dbe4ea',lw=.8)
    ax.spines[:].set_visible(False)


def draw_bars(exp, data, n, record):
    def metric(name, keys, field, op=None):
        rows=[r for r in data[name] if op is None or r['operation']==op]
        values=reduce_runs(rows, keys, field, n)
        for key,value in values.items():
            record.append(dict(metric=field,**dict(zip(keys,key)),mean=value))
        return values
    colors, series = PALETTE, LABELS
    panels={}
    if exp=='exp-9':
        title='Redis migration waits and tail latency'
        series=('UCR-1','UCR-512','Split-phase unmap','Remap only','Both')
        cases=('ucr-1','ucr-512','cpu-unmap-512','type2-remap','type2-both')
        colors=(RUST,BLUE,'#82609e','#cf9228',GREEN)
        for label,name,col in [('Completed waits per run','faults.csv','completed_waits'),
                               ('Mean blocking time (µs)','faults.csv','mean_wait_us'),
                               ('Pooled p99.99 (µs)','latency.csv','p99_99_us')]:
            v=metric(name,('case','workload'),col,'ALL' if col=='p99_99_us' else None)
            panels[label]=[('YCSB-'+wl[0].upper(),'', [v[c,wl] for c in cases]) for wl in WORK]
    elif exp=='exp-10a':
        title='Read p99.99 by promotion policy (µs)'
        v=metric('p99_99.csv',('database','workload','policy','case'),'read_p99_99_us')
        for db in ('memcached','tarantool'):
            panels[DATABASES[db]]=[(label,'YCSB-'+wl[0].upper(),
                [v[db,wl,p,c] for c in ('ucr-1','ucr-512','type2-512-both-opt')])
                for wl in WORK for p,label in [('damon','DAMON'),('m5','static_m5')]]
    elif exp=='exp-10b':
        title='CMD-C pooled p99.99 by migration batch (µs)'
        series=('64 pages','256 pages','512 pages')
        colors=('#71bbba','#317d99','#173f68')
        v=metric('p99_99.csv',('database','workload','outer_pages'),'p99_99_us')
        for db,label in DATABASES.items():
            panels[label]=[('YCSB-'+wl[0].upper(),'', [v[db,wl,b] for b in BATCH]) for wl in WORK]
    elif exp=='exp-10c':
        title='Migration time per successful page'
        v=metric('migration_per_page.csv',('benchmark','case'),'migration_call_us_per_page')
        panels['Migration call (µs/page)']=[(bench.upper(),'', [v[bench,c] for c in SCHEMES])
                                           for bench in ('bc','bfs','cc')]
    elif exp=='exp-11':
        title='Pooled p99.99 by copy backend and migration batch (µs)'
        series, colors=('UCR-DSA','CMD-C'), (BLUE,GREEN)
        v=metric('pooled.csv',('database','workload','outer_pages','backend'),'p99.99_us','ALL')
        for db,label in DATABASES.items():
            panels[label]=[(b,'YCSB-'+wl[0].upper(),[v[db,wl,b,k] for k in ('ucr-dsa','type2')])
                           for wl in WORK for b in BATCH]
    fig,axes=plt.subplots(1,len(panels),figsize=({1:9,2:12,3:15}[len(panels)],5.5))
    fig.subplots_adjust(left=.067,right=.979,top=.69,bottom=.20,wspace=.24)
    for ax,(name,groups) in zip(fig.axes,panels.items(),strict=True):
        style(ax)
        bars(ax,name,groups,series,colors)
    if exp in ('exp-10a','exp-10b','exp-11'):
        ymax=max(a.get_ylim()[1] for a in fig.axes)
        for a in fig.axes:
            a.set_ylim(0,ymax)
            a.yaxis.set_major_formatter(StrMethodFormatter('{x:,.0f}'))
    fig.legend(handles=[Patch(color=c,label=s) for c,s in zip(colors,series)],loc='upper left',
               bbox_to_anchor=(.037,.86),ncol=len(series),frameon=False,labelcolor=INK,fontsize=10)
    return fig,title


def draw_gups(data,n,record,snc2):
    profiles={(int(r['period_s']),int(r['shifts'])) for r in data['summary.csv']}
    if len(profiles)!=1:
        raise ValueError('Cannot combine different GUPS intervals')
    period,shifts=profiles.pop()
    seconds=period*shifts
    samples=[r for r in data['per_second.csv'] if int(r['interval'])>0]
    traces=reduce_runs(samples,('case','repeat','sample'),'reads_per_s',n)
    peaks=reduce_runs(data['peak_qps.csv'],('case','repeat','shift'),'peak_qps',n)
    fig=plt.figure(figsize=(14,11.3))
    grid=fig.add_gridspec(4,2,height_ratios=(1,1,1,1.5),hspace=.58,wspace=.15,
                         left=.075,right=.972,top=.88,bottom=.072)
    bottom=fig.add_subplot(grid[3,:])
    style(bottom)
    for i,(case,label,color) in enumerate(zip(SCHEMES,LABELS,PALETTE)):
        for j,rep in enumerate(('1','2')):
            ax=fig.add_subplot(grid[i,j])
            style(ax)
            values=[traces[case,rep,str(s+30)] for s in range(1,seconds+1)]
            for s,value in enumerate(values,1):
                record.append(dict(metric='reads_per_s',case=case,repeat=rep,second=s,shift='',mean=value))
            ax.set_title(f'{label}    /    Pass {rep}',color=color,loc='left',size=11,fontweight='bold')
            for start in range(0,seconds,2*period):
                ax.axvspan(start,start+period,color='#eaf0f5',zorder=0)
            ax.plot(range(1,seconds+1),[v/1e6 for v in values],color=color,lw=1.7)
            ax.set(xlim=(0,seconds),xticks=range(0,seconds+1,period),yticks=(0,500,1000))
            ax.tick_params(labelsize=8.5)
            if not j:
                ax.set_ylabel('M reads/s',fontsize=10,color=SUB)
        points=[mean(peaks[case,r,str(k)] for r in ('1','2')) for k in range(1,shifts+1)]
        for k,value in enumerate(points,1):
            record.append(dict(metric='peak_qps',case=case,repeat='both',second='',shift=k,mean=value))
        bottom.plot(range(1,shifts+1),[v/1e6 for v in points],color=color,lw=2.2,marker=('o','s','D')[i],
                    markersize=5.5,label=label)
    top=max(1100,1.06*max(traces.values())/1e6)
    for ax in fig.axes:
        ax.set_ylim(0,top)
    bottom.set_title('Mean of the two pass peaks by hotspot interval',loc='left',color=INK,fontweight='bold')
    bottom.set(xlim=(.7,shifts+.3),xticks=range(1,shifts+1),xlabel=f'Hotspot interval  ({period} seconds each)',ylabel='M reads/s')
    bottom.legend(frameon=False,ncol=3,loc='lower right',fontsize=10)
    topo='SNC-2 · nodes 0 and 2' if snc2 else 'SNC off · nodes 0 and 1'
    fig.text(.037,.928,f'{topo}    /    12 GiB array    /    6 GiB hotspot    /    16 workers    /    MGLRU off    /    Shading alternates every {period} seconds',
             fontsize=10,color=SUB)
    return fig,'GUPS throughput by second after warmup'


def gups_profile(sweeps, snc2=None):
    configs = [json.loads((p/'config.json').read_text()) for p in sweeps]
    profiles = {(c.get('cxl_node',1), c.get('period_s',11)) for c in configs}
    if len(profiles) != 1:
        raise ValueError('Cannot mix GUPS topologies or hotspot intervals')
    node, period = profiles.pop()
    if node not in (1,2) or period not in (7,8,11) or (snc2 is not None and snc2 != (node==2)):
        raise ValueError('Invalid GUPS profile or topology mismatch')
    tag = 'exp-10d'
    if (node, period) != (2,7):
        tag += '-snc2' if node==2 else '-snc-off'
        if period != 11:
            tag += f'-{period}s'
    return tag, node==2, period


def export(exp, sweeps, results, origin, snc2=None):
    tag = exp
    if exp=='exp-10d':
        tag, snc2, period = gups_profile(sweeps, snc2)
    data_dir = results/f'{tag}-data'
    if data_dir.is_symlink():
        raise ValueError(f'Expected a directory at {data_dir}')
    data_dir.mkdir(parents=True,exist_ok=True)
    # All inputs and plots are ready before either latest link changes.
    with tempfile.TemporaryDirectory(prefix='.draft-',dir=data_dir) as draft:
        tmp = Path(draft)
        combined=defaultdict(list)
        for i,sweep in enumerate(sweeps,1):
            for name,rows in inputs(exp,sweep,tmp/f'iteration-{i}',snc2).items():
                combined[name].extend(dict(r,iteration=i) for r in rows)
        for name,rows in combined.items():
            write(tmp/name,rows)
        values=[]
        n=len(sweeps)
        fig,title=(draw_gups(combined,n,values,snc2) if exp=='exp-10d' else draw_bars(exp,combined,n,values))
        write(tmp/'plot-values.csv',values)
        fig.text(.037,.964 if exp=='exp-10d' else .923,f'Figure {exp[4:]}    /    {title}',fontsize=16,
                 fontweight='bold',color=INK,va='center')
        annotation=f'{n} iteration' + ('s averaged' if n>1 else '')
        if origin=='replay':
            annotation+='    ·    saved-result replay'
        fig.text(.965,.018 if exp=='exp-10d' else .039,annotation,ha='right',fontsize=9,color=SUB)
        image=tmp/'result.png'
        fig.savefig(image, dpi=165,facecolor='white')
        plt.close(fig)
        meta=dict(experiment=tag,origin=origin,iterations=n,sweeps=[str(p) for p in sweeps],
                  created=datetime.now(timezone.utc).isoformat(),
                  aggregation='Arithmetic mean across iterations. Zero-wait trials have no mean wait time.')
        if exp=='exp-10d':
            meta.update(topology='snc2' if snc2 else 'snc-off', period_s=period, passes_per_iteration=2)
        (tmp/'source.json').write_text(json.dumps(meta,indent=2)+'\n')
        with (tmp/'SHA256SUMS').open('w') as out:
            for p in sorted(tmp.rglob('*')):
                if p.is_file() and p.name!='SHA256SUMS':
                    print(hashlib.sha256(p.read_bytes()).hexdigest(), ' '+p.relative_to(tmp).as_posix(),file=out)
        version = data_dir/(origin+'-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
        tmp.chmod(0o755)
        tmp.rename(version)
    def link(path,target):
        if path.exists() and not path.is_symlink():
            raise ValueError(f'Preserving existing unmanaged file {path}')
        draft=path.with_name('.'+path.name+'.'+str(os.getpid()))
        draft.symlink_to(target)
        draft.replace(path)
    # Keep all previous versions. The fixed PNG name follows the same latest
    # pointer as the table shortcuts, including when a new capture is published.
    for name in (*TABLES[exp], 'plot-values.csv', 'source.json','SHA256SUMS'):
        link(data_dir/name,Path('latest')/name)
    link(results/f'{tag}-result.png',Path(data_dir.name)/'latest/result.png')
    link(data_dir/'latest',version.name)
    print(f'Published {version} and {results/tag}-result.png',flush=True)
