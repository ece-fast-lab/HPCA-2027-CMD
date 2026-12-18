"""Offline Figure 12 plotting from a validated sweep."""
import csv
from pathlib import Path

from validate import FILES, SIZES


def plot(root, exp, output=None):
    root = Path(root)
    dest = Path(output) if output else root / f'result-{exp}.png'
    with (root / FILES[exp]).open() as f:
        rows = list(csv.DictReader(f))
    if not rows or any(r['verified'] != 'PASS' or r['experiment'] != exp for r in rows):
        raise ValueError('Expected a verified Figure 12 CSV')
    render(rows, exp, dest)


def render(rows, exp, dest):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.ticker import StrMethodFormatter
    from matplotlib.patches import Patch
    metric = 'ns_per_chase' if exp == '12a' else 'mops_s'
    points = {(r['case'], int(r['size_mib'])):float(r[metric]) for r in rows}
    if len(points) != len(rows):
        raise ValueError('Repeated points')
    fig, ax = plt.subplots(figsize=(8.6, 5), layout='constrained')
    ax.set_axisbelow(True)
    ax.grid(axis='y', color='#dde3ea', lw=0.8)
    ax.spines[['top','right']].set_visible(False)
    ax.tick_params(length=0, pad=7)
    ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.0f}'))
    if exp == '12a':
        styles = [('local','Local','#2669ad','o','-'), ('local-hwpf','Local + HWPF','#2669ad','^','--'),
                  ('cxl','CXL','#95442b','s','-'), ('cxl-hwpf','CXL + HWPF','#bf6624','v','--'),
                  ('cxl-cmdp','CXL + CMD-P','#006c62','D','-')]
        for case, name, color, marker, line in styles:
            xs = [size for size in SIZES[exp] if (case,size) in points]
            if xs:
                ax.plot([str(i) for i in xs], [points[case,i] for i in xs], marker=marker, ls=line,
                        label=name, color=color, lw=2.2, ms=6, markeredgewidth=.8, markeredgecolor='white')
        ax.set(xlabel='Buffer size (MiB)', ylabel='Nanoseconds per dependent load')
        ax.set_ylim(bottom=0)
        ax.legend(loc='lower center', bbox_to_anchor=(.5,1.01), ncol=5, frameon=False, fontsize=9)
    else:
        styles = [('', 'No prefetch', '#465877'), ('-hwpf','HWPF','#d78836'), ('-cmdp','CMD-P','#00796d')]
        ticks, names, legend = [], [], {}
        for name, title in [('local','Local DRAM'), ('cxl','CXL')]:
            bars = [(desc,color,points[name+suffix,1024]) for suffix,desc,color in styles
                    if (name+suffix,1024) in points]
            if not bars:
                continue
            x = len(names)
            ticks.append(x)
            names.append(title)
            for j, (desc, color, val) in enumerate(bars):
                r = ax.bar(x+(j-(len(bars)-1)/2)*.24, val, .21, color=color)
                ax.bar_label(r, labels=[f'{val:,.0f}'], padding=5)
                legend[desc] = Patch(color=color, label=desc)
        ax.set_xticks(ticks, names)
        ax.set(xlim=(-.55, len(names)-.45), ylim=(0, max(points.values())*1.16),
               ylabel='Million 64-bit additions per second')
        ax.legend(handles=list(legend.values()), frameon=False, loc='lower center',
                  bbox_to_anchor=(.5,1.01), ncol=3)
    fig.savefig(dest, dpi=190)
    plt.close(fig)
    print(dest)
