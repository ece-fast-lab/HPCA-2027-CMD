"""Reproduce the time traces and the 14-point peak lines directly from a completed sweep."""
import argparse
import csv
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'software/cmdc/gups'))
from statistics import mean
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.ticker import StrMethodFormatter
from collect import CASES, DEFAULT_PERIOD, LEGACY_PERIOD, check_cache, WARMUP, SHIFTS, TOTAL, REPEATS, ARGS, LIMIT, measurements, plan, require, write_csv

NAMES = ('UCR-1','UCR-512','CMD-C-512')
LABELS = ('UCR-1','UCR-512','CMD-C 512')


def read(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def load(root):
    require((root/'exit_status').read_text().strip() == 'complete' and not (root/'running').exists(),
            'expected a completed 10d sweep')
    cfg = json.loads((root/'config.json').read_text())
    require(cfg['mglru_during']=='0x0000' and cfg['reset']=='node0-memory.reclaim'
            and cfg['cooldown_s']==30 and cfg['allocation']=='kernel-default', 'wrong GUPS profile')
    cxl = cfg.get('cxl_node', 1)  # Original SNC-off captures predate the explicit selector.
    require(cxl in (1, 2), 'unrecognized CXL node')
    if cxl == 2:
        require(cfg['topology']=='snc2' and cfg['gups_mems']=='0,2' and cfg['manager_memory_node']==1 and cfg['writer_mems']=='0,2'
                and 'memmap=241G!4G' in cfg['cmdline'].split(), 'wrong SNC-2 profile')
    mask = json.loads((root/'mglru.json').read_text())
    require(mask['after']==mask['original']=='0x0007' and mask['during']=='0x0000', 'MGLRU state mismatch')
    require(json.loads((root/'final-idle.json').read_text())['valid'], 'missing final idle check')
    summary = read(root/'summary.csv')
    require(len(summary)==TOTAL, 'expected six runs')
    peaks, traces, averages, seconds = [], {}, {}, []
    for (stage,period,rep,case), run in zip(plan(cfg.get('period_s',LEGACY_PERIOD)), summary, strict=True):
        require((run['stage'],int(run['period_s']),int(run['repeat']),run['case'])==(stage,period,rep,case)
                and (int(run['mode']),int(run['batch']))==CASES[case], 'wrong case order or mode')
        folder = root/stage/case
        check = json.loads((folder/'validation.json').read_text())
        command = json.loads((folder/'commands.json').read_text())
        reset = json.loads((folder/'reset.json').read_text())
        require(reset['passed'] and reset['removed'] and check['passed'] and check['completed_intervals']==SHIFTS
                and check['case']==case and check['copy_delta']['copy_errors']==0, 'incomplete case')
        require(command['manager'][-len(ARGS):]==ARGS and command['workload'][-3:]==['16','move',str(period)]
                and command['hotspot_gib']==6 and command['working_set_gib']==12
                and command['period_s']==period and command['duration_s']==WARMUP+SHIFTS*period
                and run['period_min']==run['period_max']=='256' and run['adaptive_updates']=='0', 'wrong tracker profile')
        trace = read(folder/'progress.csv')
        require(command.get('cxl_node',1)==cxl, 'GUPS launch topology disagrees with campaign')
        if cxl == 2:
            from observations import worker_placement, validate_writer
            if period == DEFAULT_PERIOD:
                require(cfg.get('pre_manager_reclaim') and not (folder/'aborted.json').exists(),
                        'missing reclaim guard or aborted GUPS case')
                check_cache(root/stage/(case+'-cache-allocation.txt'))
                options = json.loads((folder/'type2_after.json').read_text())
                mode = CASES[case][0]
                require(options['valid'] and options['mask']==(3 if mode==82 else 0)
                        and options['mode']==mode, 'wrong Type2 options')
                for phase in ('before','released','after'):
                    state=json.loads((folder/f'placement_{phase}.json').read_text())
                    require(state['mems']=='0,2' and state['demotion'] in ('1','true')
                            and state['numa_balancing']=='0' and int(state['mglru'],0)==0,
                            'invalid GUPS placement or reclaim state')
            if 'pre_manager_reclaim' in cfg or 'pre_manager_reclaim' in command:
                import reclaim_reset
                require(cfg['pre_manager_reclaim']==command['pre_manager_reclaim']==reclaim_reset.RECOVERY,
                        'wrong pre-manager reclaim policy')
                reclaim_reset.verify_recovery(folder)
            validate_writer(json.loads((folder/'manager_placement.json').read_text()),command,
                            (folder/'manager.log').read_text())
            require(command['gups_mems']=='0,2' and command['manager'][:4]==['numactl','-C','31','--membind=1']
                    and all(row['allowed_mems']=='0,2' and int(row['anon_node1_bytes'])==0
                            and int(row['mglru'],0)==0 for row in trace), 'invalid SNC-2 placement')
            require(min(worker_placement(folder/'gups_numa_maps_before_manager.txt',2))>0,
                    'GUPS failed to occupy both nodes')
            worker_placement(folder/'gups_numa_maps_after.txt',2)
        seq, _, windows, stats = measurements((folder/'output.log').read_text(), period, trace)
        require(all(float(run[k])==v and check['metrics'][k]==v for k,v in stats.items()),
                f'raw GUPS measurements disagree with {folder}')
        traces[case, rep] = seq[WARMUP:]
        averages[case, rep] = stats['avg_mqps']
        for s in seq:
            seconds.append(dict(case=case, repeat=rep, sample=s['sample'], interval=s['shift'],
                                second_in_shift=s['age'], reads=s['reads'], elapsed_ns=s['ns'],
                                reads_per_s=f"{s['qps']:.3f}", dram_pct=s['dram_pct']))
        for interval, w in enumerate(windows, 1):
            start = WARMUP+(interval-1)*period
            window = seq[start:start+period]
            best = max(window, key=lambda v:v['qps'])
            require(start==w['switch_s'] and best['sample']==start+w['peak_second'], 'misaligned hotspot sample')
            cold = w['start_dram_pct']<50
            resident = [w['start_dram_pct'], *[v['dram_pct'] for v in window]]
            stuck = resident[0]<90 and w['submitted']>=10**6 and max(resident)-min(resident)<1
            peaks.append(dict(case=case, repeat=rep, shift=interval, first_sample=start+1, last_sample=start+period,
                              peak_sample=best['sample'], peak_qps=f"{best['qps']:.3f}",
                              **{k:w[k] for k in ('avg_mqps','final2_mqps','start_dram_pct','end_dram_pct',
                                                'first_90pct','first_900m','submitted','helper_pages','demotions_system')},
                              cold=int(cold), cold_recovery=int(cold and w['new_hot_sustained']), stall=int(stuck)))
    return peaks, traces, averages, seconds


def draw_peaks(rows, path, system, period):
    peaks = []
    for ix in range(1, SHIFTS+1):
        vals=[]
        for case in CASES:
            pair = [r for r in rows if r['case']==case and r['shift']==ix]
            require(sorted(r['repeat'] for r in pair)==[1,2], 'need both pass peaks')
            vals.append(mean(float(r['peak_qps'])/1e6 for r in pair))
        peaks.append(vals)
    colors = ("#b75419", "#225996", "#007462")
    ink, muted = "#152F43", "#496276"
    fig = plt.figure(figsize=(14, 7.5))
    ax = fig.add_axes([.097, .305, .867, .45])
    fig.text(.04, .925, "Peak GUPS throughput per hotspot interval", fontsize=21, weight="bold", color=ink)
    fig.text(.041, .87, f"{system}   /   type2-ab   /   MGLRU off   /   Cgroup reclaim before each run   /   6 GiB hotspot   /   12 GiB working set",
             fontsize=11, color=muted)
    for j in range(1, SHIFTS+1, 2):
        ax.axvspan(j-.5, j+.5, color="#EDF2F7", lw=0, zorder=0)
    for i, (label, color) in enumerate(zip(LABELS, colors, strict=True)):
        vals = [row[i] for row in peaks]
        ax.plot(range(1, SHIFTS+1), vals, color=color, linewidth=2.4,
                marker=("s", "D", "o")[i], markersize=(6.5, 8, 7)[i],
                linestyle=((0, (1.7, 1.7)), (0, (5, 2)), "-")[i],
                markeredgewidth=1.7, markeredgecolor=color,
                markerfacecolor="white" if i == 1 else color,
                label=f"{label}    {mean(vals):,.1f} M reads/s", zorder=2+i)
        ax.text(-.02, -.23-i*.087, label, transform=ax.transAxes, va="center", ha="right",
                color=color, fontsize=10, weight="bold")
        for j, val in enumerate(vals, 1):
            ax.text(j, -.23-i*.087, f"{val:,.1f}", transform=ax.get_xaxis_transform(),
                    color=ink, ha="center", va="center", fontsize=10)
    ax.set(xlim=(.5, SHIFTS+.5), ylim=(0, 1100), xticks=range(1, SHIFTS+1), yticks=range(0,1001,250))
    ax.legend(ncol=3, frameon=False, loc="lower left", bbox_to_anchor=(-.01,1.015), fontsize=11, labelcolor=ink)
    ax.set_ylabel("Million reads/s", fontsize=11, color=ink, labelpad=11)
    ax.set_xlabel(f"Hotspot interval ({period} seconds each)", fontsize=11, color=ink, labelpad=8)
    ax.tick_params(length=0, colors=muted, labelsize=10, pad=6)
    ax.yaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
    ax.spines[:].set_visible(False)
    ax.grid(axis="y",color="#d3dfe5",lw=.8)
    fig.text(.5, .049, "Points average the two pass peaks. Shading alternates between hotspots. The legend averages all 28 peaks per scheme.",
             fontsize=10, color=muted, ha="center")
    fig.savefig(path, dpi=165)
    plt.close(fig)


def draw_time(traces, averages, path, system, period):
    seconds=period*SHIFTS
    ink='#152F43'
    muted='#496276'
    colors=['#b75419','#225996','#007462']
    plt.rcParams.update({'font.family':'DejaVu Sans','font.size':10,'text.color':ink,
                         'axes.labelcolor':muted,'xtick.color':muted,'ytick.color':muted,
                         'axes.spines.top':False,'axes.spines.right':False,'axes.spines.left':False,
                         'axes.spines.bottom':False,'axes.titleweight':'bold','axes.titlesize':12,
                         'axes.titlecolor':ink,'axes.titlelocation':'left'})
    fig,axs=plt.subplots(3,2,figsize=(14,8.7),sharex=True,sharey=True)
    fig.subplots_adjust(top=.827,left=.073,right=.96,bottom=.131,hspace=.44,wspace=.12)
    fig.text(.038,.927,'GUPS throughput after a fresh cgroup reclaim before each run',fontsize=19,weight='bold')
    fig.text(.039,.883,f'{system}   /   type2-ab   /   MGLRU off   /   12 GiB total   /   6 GiB hotspot   /   {period}-second shifts   /   16 workers   /   Demotion enabled',color=muted,fontsize=11)
    for i,scheme in enumerate(NAMES):
        for j,rep in enumerate(range(1,REPEATS+1)):
            ax=axs[i,j]
            case = tuple(CASES)[i]
            series = traces[case,rep]
            ax.set_title(f'{scheme}    /    Run {rep}',color=colors[i],pad=8)
            ax.set(xlim=(0,seconds),ylim=(0,1110),yticks=[0,500,1000],xticks=range(0,seconds+1,period))
            ax.tick_params(length=0,pad=5,labelsize=9)
            if j==0:ax.set_ylabel('M reads/s',labelpad=7)
            if i==2:ax.set_xlabel('Seconds after warmup',labelpad=9)
            for t in range(0,seconds,2*period):
                ax.axvspan(t,t+period,color='#EDF2F7',lw=0,zorder=0)
            for y in (0,500,1000):ax.axhline(y,linewidth=.8,color='#CFDBE4',zorder=1)
            x = range(1, seconds+1)
            require(len(series)==len(x), "incomplete measured trace")
            ax.text(1,1.072,f"Mean {averages[case,rep]:,.1f} M reads/s",transform=ax.transAxes,
                    ha='right',va='bottom',color=muted,fontsize=10)
            ax.plot(x,[float(v['qps'])/1e6 for v in series],color=colors[i],lw=1.85,zorder=2)
    fig.text(.5,.03,'One sample per second after a 30-second warmup. Shading alternates between the two 6 GiB regions.',ha='center',color=muted,fontsize=10)
    fig.savefig(path,dpi=165)
    plt.close(fig)


def verify_final(root):
    cfg = json.loads((root/'config.json').read_text())
    require(cfg.get('cxl_node')==2 and cfg.get('period_s')==7 and cfg.get('pre_manager_reclaim'),
            'expected the final SNC-2 seven-second profile')
    peaks, _, _, seconds = load(root)
    idle = json.loads((root/'final-idle.json').read_text())
    cleanup = json.loads((root/'cleanup.json').read_text())
    require(cleanup['mglru']=='0x0007' and cleanup['groups_drained']==idle['issued_copy_groups']==idle['csr']['35']
            and not any(idle['csr'][k] for k in ('8','9','24','27')), 'unverified GUPS shutdown')
    if (root/'helper.json').exists() and json.loads((root/'helper.json').read_text())['integrated']:
        restored = json.loads((root/'restored-idle.json').read_text())
        require(cleanup['loaded_after'] and restored['valid'] and restored['csr']==idle['csr']
                and restored['srcversion']!=idle['srcversion'], 'standard helper restoration failed')
    for name, rows in [('peak_qps.csv', peaks), ('per_second.csv', seconds)]:
        expected = [{k: '' if v is None else str(v) for k,v in row.items()} for row in rows]
        require(read(root/name)==expected, f'{root/name} differs from the original traces')
    require(len(peaks)==84 and len(seconds)==768 and sum(int(r['interval'])>0 for r in seconds)==588,
            'incomplete 10d data')


def render(root, out, peak_file=None):
    peaks, traces, averages, seconds = load(root)
    out.mkdir(parents=True,exist_ok=True)
    write_csv(out/'peak_qps.csv', peaks)
    write_csv(out/'per_second.csv', seconds)
    cfg = json.loads((root/'config.json').read_text())
    system = 'SPR4 SNC-2 (0,2)' if cfg.get('cxl_node')==2 else 'SPR4'
    period=cfg.get('period_s',LEGACY_PERIOD)
    draw_peaks(peaks, peak_file or out/'result-10d.png',system,period)
    draw_time(traces, averages, out/'result-10d-seconds.png',system,period)
    print(f'Verified {TOTAL} runs, {len(peaks)} peaks and {len(seconds)-WARMUP*TOTAL} measured seconds in {root}')
    print('Scheme     Mean M reads/s     Mean peak M reads/s')
    for name,case in zip(NAMES,CASES,strict=True):
        avg=mean(averages[case,r] for r in range(1,REPEATS+1))
        peak=mean(float(v['peak_qps'])/1e6 for v in peaks if v['case']==case)
        print(f'{name:11}{avg:14.1f}{peak:25.1f}')


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path,help='completed GUPS sweep')
    parser.add_argument('--output-dir',type=Path,help='write tables and figures elsewhere')
    parser.add_argument('-o','--output',type=Path,help='override the peak PNG filename')
    parser.add_argument('--verify-final',action='store_true',help='verify the final profile and tables without writing')
    args=parser.parse_args()
    if args.verify_final:
        verify_final(args.root)
    else:
        render(args.root, args.output_dir or args.root, args.output)
