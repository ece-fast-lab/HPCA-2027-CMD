"""Group application latencies by input, including filtered sweeps."""
from pathlib import Path

import scaling
from app_validate import MODES, collect, reference


def plot_reference(exp, assets, output=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    dest = Path(output) if output else Path(f'reference-{exp}.png')
    render(plt, reference(exp, assets), exp, dest)


def plot(root, exp, output=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    root = Path(root)
    dest = Path(output) if output else root / f'result-{exp}.png'
    render(plt, collect(root, exp), exp, dest)


def render(plt, data, exp, dest):
    if exp in scaling.EXPERIMENTS:
        return plot_scaling(plt, data, dest)
    hnsw = exp == '13a'
    metric = 'us_per_query' if hnsw else 'seconds'
    modes = [m for m in MODES[exp] if any(r['case'] == m for r in data)]
    dims = sorted({r['dimension'] for r in data})
    colors = {'none':'#84929c', 'hwpf':'#34669c', 'swpf':'#7bb4ce', 'hw+sw':'#745288', 'cmd-p':'#cc5e19'}
    labels = {'none':'No prefetch', 'hwpf':'HWPF', 'swpf':'SWPF', 'hw+sw':'HW + SW', 'cmd-p':'CMD-P'}
    if any(r.get('hint_format') == 'fid1' for r in data):
        labels['cmd-p'] = 'CMD-P 16-ID'
    if data[0].get('backend') == 'llvm':
        labels['cmd-p'] = 'LLVM ' + labels['cmd-p']
    fig, axes = plt.subplots(1, len(dims), figsize=(6.1*len(dims), 4.25), squeeze=False)
    for ax,d in zip(axes[0], dims):
        rows = [r for r in data if r['dimension'] == d]
        for i, mode in enumerate(modes):
            group = [r for r in rows if r['case'] == mode]
            width = 0.78 / len(modes)
            x = [j + (i-(len(modes)-1)/2)*width for j in range(len(group))]
            ax.bar(x, [r[metric] for r in group], width*0.93, label=labels[mode], color=colors[mode])
            if i == 0:
                ax.set_xticks(range(len(group)))
                ax.set_xticklabels([f"M{r['m']}" if hnsw else r['dataset'].title() for r in group])
        ax.set_title(f'HNSW · {d} dimensions' if hnsw else 'MERCI · one worker', loc='left', weight='bold')
        ax.set_ylabel('Latency (µs/query)' if hnsw else 'Mean time (s/pass)')
        ax.set_axisbelow(True)
        ax.yaxis.grid(True, color='#dce3eb')
        for edge in ('top','right'):
            ax.spines[edge].set_visible(False)
    fig.legend(*axes[0][0].get_legend_handles_labels(), loc='lower center', ncol=len(modes), frameon=False)
    fig.tight_layout(rect=[0, .09, 1, 1], w_pad=2.2)
    fig.savefig(dest, dpi=180, bbox_inches='tight')
    plt.close(fig)
    print(dest)


def plot_scaling(plt, data, dest):
    from matplotlib.ticker import MaxNLocator
    apps = [name for name in ('hnsw','merci') if any(r['app'] == name for r in data)]
    fig, axes = plt.subplots(1, len(apps), squeeze=False, figsize=(7.4*len(apps), 4.7))
    for ax, name in zip(axes[0], apps):
        rows = [r for r in data if r['app'] == name]
        def series(row):
            if row['case'] == 'cmd-p':
                return ('CMD-P' if name == 'hnsw' else
                        'CMD-P 16-ID' if row['hint_format'] == 'fid1' else 'CMD-P VA')
            return {'none':'None', 'hwpf':'HWPF', 'hw+sw':'HW+SW'}[row['case']]
        colors = {'None':'#4776a4', 'HW+SW':'#ed9d39', 'HWPF':'#ed9d39',
                  'CMD-P':'#117e78', 'CMD-P 16-ID':'#117e78', 'CMD-P VA':'#79619f'}
        modes = list(dict.fromkeys(map(series, rows)))
        datasets = list(dict.fromkeys(r['dataset'] for r in rows))
        points = list(dict.fromkeys((r['dataset'],r['threads']) for r in rows))
        values = {(r['dataset'], r['threads'], series(r)):r['speedup_vs_none'] for r in rows}
        x = [j + .42*datasets.index(d) for j,(d,n) in enumerate(points)]
        width = .81 / len(modes)
        for i, mode in enumerate(modes):
            legend = 'LLVM ' + mode if mode.startswith('CMD-P') and rows[0].get('backend') == 'llvm' else mode
            ax.bar([v+(i-(len(modes)-1)/2)*width for v in x],
                   [values[d,n,mode] for d,n in points], width*.93, label=legend, color=colors[mode])
        for d in datasets:
            loc = [v for v,(key,_) in zip(x,points) if d == key]
            text = 'M' + d.split('-m')[1] if name == 'hnsw' else d.title()
            ax.text(sum(loc)/len(loc), -.12, text, ha='center', transform=ax.get_xaxis_transform(),
                    fontsize=10, fontweight='bold')
        ax.set_xticks(x)
        ax.set_xticklabels([f'{n}T' for d,n in points])
        ax.set_ylabel('Speedup vs. no prefetch at the same thread count')
        ax.yaxis.set_major_locator(MaxNLocator(nbins=7))
        ax.set_ylim(0, max(values.values())*1.23)
        ax.axhline(1, lw=.9, ls='--', color='#354054', zorder=2)
        if name == 'hnsw':
            title = 'HNSW  ·  128 dimensions'
            four = [r for r in rows if r['cmdp'] and r['threads'] == 4]
            if four:
                title += ('  ·  4T hints 16–39' if four[0].get('policy') == 'n16-p3'
                          else '  ·  4T full list')
        else:
            count = rows[0]['samples']
            title = f'MERCI  ·  {count} pass' + ('es' if count != 1 else '')
        ax.set_title(title, loc='left', weight='bold', pad=12)
        ax.set_axisbelow(True)
        ax.yaxis.grid(True, color='#dce3eb')
        ax.legend(frameon=False, ncol=len(modes), loc='upper center')
        for edge in ('top','right'):
            ax.spines[edge].set_visible(False)
    fig.tight_layout(w_pad=2.0)
    fig.savefig(dest, dpi=180, bbox_inches='tight')
    plt.close(fig)
    print(dest)
