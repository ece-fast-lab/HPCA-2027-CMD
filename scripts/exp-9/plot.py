#!/usr/bin/env python3
"""Draw the three Redis migration figures from a validated exp-9 sweep."""
import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import mean

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.ticker import MaxNLocator, StrMethodFormatter


SCHEMES = {
    'ucr-1': ('UCR-1', '#315482', ''),
    'ucr-512': ('UCR-512', '#66a6bf', '//'),
    'cpu-unmap-512': ('CPU split unmap (512)', '#898089', 'xx'),
    'type2-unmap': ('Type2 unmap only', '#777777', 'xx'),
    'type2-remap': ('Type2 remap only', '#c27933', '..'),
    'type2-both': ('Type2 both', '#277469', '\\\\'),
}


def read_rows(path, delimiter=','):
    with path.open(newline='') as f:
        return list(csv.DictReader(f, delimiter=delimiter))


def key(row):
    return row['case'], row['workload'], row['iteration']


def load_metrics(folder):
    matrix = read_rows(folder / 'matrix.tsv', '\t')
    available = {key(row) for row in matrix if row['availability'] == 'available'}
    faults = read_rows(folder / 'faults.csv')
    pooled = [r for r in read_rows(folder / 'latency.csv') if r['operation'] == 'ALL']
    for rows in (faults, pooled):
        if len(rows) != len(available) or {key(row) for row in rows} != available:
            raise ValueError('Result rows differ from the runnable matrix')
    tail = {key(row): float(row['p99_99_us']) for row in pooled}
    by_cell = defaultdict(list)
    for row in faults:
        n = int(row['completed_waits'])
        latency = float(row['mean_wait_us']) if n else None
        p99 = tail[key(row)]
        if n < 0 or (latency is not None and not (math.isfinite(latency) and latency >= 0)) or not (math.isfinite(p99) and p99 >= 0):
            raise ValueError(f'Invalid measured value for {key(row)}')
        by_cell[key(row)[:2]].append((n, latency, p99))
    metrics = {}
    for cell, reps in by_cell.items():
        count = sum(n for n, _, _ in reps)
        metrics[cell] = (count / len(reps), sum(n * us for n, us, _ in reps if n) / count if count else None,
                         mean(p for _, _, p in reps))
    return matrix, metrics


def render(folder):
    matrix, metrics = load_metrics(folder)
    cases = [case for case in SCHEMES if any(r['case'] == case for r in matrix)]
    workloads = [w for w in ('au', 'cu') if any(r['workload'] == w for r in matrix)]
    width = 0.8 / len(cases)
    legend = [Patch(facecolor=color, edgecolor='#444444', hatch=hatch, label=label)
              for label, color, hatch in (SCHEMES[case] for case in cases)]
    charts = [('a', 'Completed migration waits per run'), ('b', 'Mean migration-wait latency (µs)'),
              ('c', 'Redis operation latency, p99.99 (µs)')]
    for field, (letter, title) in enumerate(charts):
        fig, ax = plt.subplots(figsize=(8.5, 4.4))
        fig.subplots_adjust(left=.13, bottom=.19, top=.77, right=.97)
        ax.set_axisbelow(True)
        ax.grid(axis='y', alpha=.22)
        ax.spines[['right', 'top']].set_visible(False)
        ax.set_ylabel(title)
        ax.set_xticks(range(len(workloads)), ['YCSB-A' if w == 'au' else 'YCSB-C' for w in workloads])
        ax.set_xlim(-.52, len(workloads)-.48)
        ax.set_ylim(bottom=0)
        ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.0f}' if field == 0 else '{x:,.2f}'))
        if field == 0:
            ax.yaxis.set_major_locator(MaxNLocator(integer=True, nbins=6))
        for i, workload in enumerate(workloads):
            for j, case in enumerate(cases):
                x = i + (j - (len(cases)-1) / 2) * width
                values = metrics.get((case, workload))
                if values is None or values[field] is None:
                    label = 'N/A' if values is None else 'No waits'
                    ax.annotate(label, (x, 0), xytext=(0, 5), textcoords='offset points',
                                ha='center', va='bottom', fontsize=8, color='#555555', rotation=90)
                    continue
                _, color, hatch = SCHEMES[case]
                ax.bar(x, values[field], width * .87, color=color, edgecolor='#444444', linewidth=.7, hatch=hatch)
                if values[field] == 0:
                    ax.annotate('0', (x, 0), xytext=(0, 4), textcoords='offset points', ha='center', fontsize=8)
        ax.autoscale(enable=True, axis='y')
        ax.set_ylim(0, max(ax.get_ylim()[1], 1))
        fig.legend(handles=legend, loc='upper center', ncol=min(3, len(cases)), frameon=False)
        if any(r['availability'] == 'unavailable_on_baseline' for r in matrix):
            fig.text(.13, .035, 'N/A = Type2 unmap only is unavailable on the packaged kernel.', fontsize=8, color='#555555')
        path = folder / f'result-9{letter}.png'
        tmp = path.with_suffix('.png.tmp')
        fig.savefig(tmp, format='png', dpi=200)
        tmp.replace(path)
        plt.close(fig)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sweep', type=Path)
    render(parser.parse_args().sweep)
