#!/usr/bin/env python3
"""Draw Figure 10b (database p99.99 across Type2 outer batches) from an exp-10b sweep."""
import argparse
import csv
import math
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.ticker import StrMethodFormatter


SCHEMES = {
    'type2-64-both-opt': ('Type2-64', '#9fd3c7', ''),
    'type2-256-both-opt': ('Type2-256', '#4a9d8f', '//'),
    'type2-512-both-opt': ('Type2-512', '#1f5c53', '\\\\'),
}
DATABASES = (('redis', 'Redis'), ('memcached', 'Memcached'), ('tarantool', 'Tarantool'))
WORKLOADS = (('au', 'YCSB-A'), ('cu', 'YCSB-C'))
METRICS = {
    'pooled': ('p99_99_us', 'p99.99 latency (µs)'),
    'read': ('read_p99_99_us', 'READ latency, p99.99 (µs)'),
}


def read_rows(path, delimiter=','):
    with path.open(newline='') as f:
        return list(csv.DictReader(f, delimiter=delimiter))


def load(folder, field):
    """Return the planned cases and {(case, db, workload): p99.99} from the sweep CSV."""
    planned = {(r['case'], r['database'], r['workload'])
               for r in read_rows(folder / 'matrix.tsv', '\t')}
    values = {}
    for row in read_rows(folder / 'p99_99.csv'):
        key = (row['case'], row['database'], row['workload'])
        if key not in planned or key in values:
            raise ValueError(f'Unexpected or duplicate row {key}')
        value = float(row[field])
        if not (math.isfinite(value) and value > 0):
            raise ValueError(f'Invalid {field} for {key}')
        values[key] = value
    return planned, values


def render(folder, output, metric):
    field, ylabel = METRICS[metric]
    planned, values = load(folder, field)
    cases = [c for c in SCHEMES if any(k[0] == c for k in planned)]
    groups = [(db, wl) for db, _ in DATABASES for wl, _ in WORKLOADS
              if any(k[1:] == (db, wl) for k in planned)]
    width = 0.8 / len(cases)

    fig, ax = plt.subplots(figsize=(8.5, 4.4))
    fig.subplots_adjust(left=.11, bottom=.17, top=.89, right=.98)
    ax.set_axisbelow(True)
    ax.grid(axis='y', alpha=.22)
    ax.spines[['right', 'top']].set_visible(False)
    ax.set_ylabel(ylabel)
    ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.0f}'))
    for i, (db, wl) in enumerate(groups):
        for j, case in enumerate(cases):
            x = i + (j - (len(cases) - 1) / 2) * width
            value = values.get((case, db, wl))
            if value is None:
                if (case, db, wl) in planned:
                    ax.annotate('N/A', (x, 0), xytext=(0, 4), textcoords='offset points',
                                ha='center', va='bottom', fontsize=7, color='#555555', rotation=90)
                continue
            _, color, hatch = SCHEMES[case]
            ax.bar(x, value, width * .87, color=color, edgecolor='#444444', linewidth=.7, hatch=hatch)
    ax.set_xlim(-.55, len(groups) - .45)
    ax.set_ylim(0, max(ax.get_ylim()[1], 1))
    ax.set_xticks(range(len(groups)), [dict(WORKLOADS)[wl] for _, wl in groups])
    ax.tick_params(axis='x', length=0)

    # Database label under each run of workloads, with separators between databases.
    blend = ax.get_xaxis_transform()
    runs = []  # [db, first index, last index]
    for i, (db, _) in enumerate(groups):
        if runs and runs[-1][0] == db:
            runs[-1][2] = i
        else:
            runs.append([db, i, i])
    for db, first, last in runs:
        ax.text((first + last) / 2, -.12, dict(DATABASES)[db], transform=blend,
                ha='center', va='top', fontsize=10)
    for _, _, last in runs[:-1]:
        ax.plot([last + .5] * 2, [0, -.19], transform=blend, color='#888888',
                linewidth=.8, clip_on=False)

    fig.legend(handles=[Patch(facecolor=c, edgecolor='#444444', hatch=h, label=l)
                        for l, c, h in (SCHEMES[case] for case in cases)],
               loc='upper center', ncol=len(cases), frameon=False)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + '.tmp')
    fig.savefig(tmp, format='png', dpi=200)
    tmp.replace(output)
    plt.close(fig)
    print(f'Wrote {output}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sweep', type=Path)
    parser.add_argument('-o', '--output', type=Path, help='PNG path (default: SWEEP/result-10b.png)')
    parser.add_argument('--metric', choices=sorted(METRICS), default='pooled',
                        help='pooled: p99_99_us (READ+UPDATE for YCSB-A, default); read: read_p99_99_us')
    args = parser.parse_args()
    render(args.sweep, args.output or args.sweep / 'result-10b.png', args.metric)
