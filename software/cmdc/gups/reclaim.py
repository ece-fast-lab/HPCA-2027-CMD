from pathlib import Path
import csv,re,sys,time,datetime
from collect import cxl_node
nodes=range(cxl_node()+1)
workers={f"kswapd{n}" for n in nodes}
root=Path(sys.argv[1])
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==sys.argv[2]
procs={}
for p in Path('/proc').glob('[0-9]*'):
    try:
        name=(p/'comm').read_text().strip()
    except OSError:
        continue
    if name in workers:
        procs[name]=p
assert set(procs)==workers, f'missing reclaim workers {workers-set(procs)}'
last=None
step=5.0
while not (root/'exit_status').exists():
    now=time.monotonic()
    starts=list(root.glob('*/*/start_monotonic_ns'))
    if starts:
        d=max(starts,key=lambda p:p.stat().st_mtime).parent
        if not (d/'validation.json').exists() and (d/'start_monotonic_ns').stat().st_size:
            z=Path('/proc/zoneinfo').read_text()
            v=Path('/proc/vmstat').read_text()
            row={'utc':datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),'case':str(d.relative_to(root)),'elapsed':round(now-int((d/'start_monotonic_ns').read_text())/1e9,4)}
            row['mglru']=Path('/sys/kernel/mm/lru_gen/enabled').read_text().strip()
            row['demotion']=Path('/sys/kernel/mm/numa/demotion_enabled').read_text().strip()
            for node in nodes:
                block=re.search(r'^Node '+str(node)+r', zone\s+Normal\s*\n(.*?)(?=^Node |\Z)',z,re.S|re.M)[1]
                flag=re.search(r'node_unreclaimable:\s+(\d+)',block)
                row[f'n{node}_unreclaimable']=flag[1] if flag else ''
                for name in ['pages free','min','low','high','nr_zone_active_anon','nr_zone_inactive_anon','nr_free_pages']:
                    m=re.search(r'^\s*'+name+r'\s+(\d+)',block,re.M)
                    if m: row['n'+str(node)+'_'+name.replace(' ','_')]=m[1]
            for zone in ['DMA','DMA32','Normal']:
                b=re.search(r'^Node 0, zone\s+'+zone+r'\s*\n(.*?)(?=^Node |\Z)',z,re.S|re.M)[1]
                row[zone+'_pcp_pages']=sum(map(int,re.findall(r'^\s*count:\s+(\d+)',b,re.M)))
                for key in ['pages free','boost','min','low','high','nr_reserved_highatomic','nr_free_cma','nr_free_highatomic']:
                    m=re.search(r'^\s*'+key+r'\s+(\d+)',b,re.M)
                    row[zone+'_'+key.replace(' ','_')]=m[1] if m else ''
            for name in ('pageoutrun','pgskip_dma','pgskip_dma32','pgskip_normal','pgrefill','pgscan_anon','pgscan_file','pgdemote_kswapd','pgdemote_direct','pgscan_kswapd','pgsteal_kswapd','pgscan_direct','pswpout','oom_kill','pgmigrate_success','pgmigrate_fail','kswapd_low_wmark_hit_quickly','kswapd_high_wmark_hit_quickly'):
                row[name]=re.search(r'^'+name+r' (\d+)',v,re.M)[1]
            for name,p in sorted(procs.items()):
                stat=(p/'stat').read_text().split()
                row[name+'_state']=stat[2]
                row[name+'_cpu_ticks']=int(stat[13])+int(stat[14])
                row[name+'_cpu']=int(stat[38])
            if not last:
                last=csv.DictWriter(sys.stdout,fieldnames=row)
                last.writeheader()
            last.writerow(row)
            sys.stdout.flush()
    time.sleep(max(.01, step-(time.monotonic()-now)))
