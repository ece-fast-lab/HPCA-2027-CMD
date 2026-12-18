#!/usr/bin/env python3
"""Draw Figure 10a (database READ p99.99) from an exp-10a sweep."""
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
    'ucr-1': ('UCR-1', '#315482', ''),
    'ucr-512': ('UCR-512', '#66a6bf', '//'),
    'type2-512-both-opt': ('Type2 both', '#277469', '\\\\'),
}
DATABASES = (('memcached', 'Memcached'), ('tarantool', 'Tarantool'))
WORKLOADS = (('au', 'YCSB-A'), ('cu', 'YCSB-C'))
POLICIES = (('damon', 'DAMON'), ('m5', 'M5'))


def read_rows(path, delimiter=','):
    with path.open(newline='') as f:
        return list(csv.DictReader(f, delimiter=delimiter))


def load(folder):
    """Return {(case, policy, db, workload): READ p99.99} for every planned case."""
    planned = {(r['case'], r['policy'], r['database'], r['workload'])
               for r in read_rows(folder / 'matrix.tsv', '\t')}
    values = {}
    for row in read_rows(folder / 'p99_99.csv'):
        key = (row['case'], row['policy'], row['database'], row['workload'])
        if key not in planned or key in values:
            raise ValueError(f'Unexpected or duplicate row {key}')
        value = float(row['read_p99_99_us'])
        if not (math.isfinite(value) and value > 0):
            raise ValueError(f'Invalid READ p99.99 for {key}')
        values[key] = value
    return planned, values


def render(folder, output):
    planned, values = load(folder)
    cases = [c for c in SCHEMES if any(k[0] == c for k in planned)]
    groups = [(db, wl, pol) for db, _ in DATABASES for wl, _ in WORKLOADS for pol, _ in POLICIES
              if any(k[1:] == (pol, db, wl) for k in planned)]
    width = 0.8 / len(cases)

    fig, ax = plt.subplots(figsize=(8.5, 4.4))
    fig.subplots_adjust(left=.11, bottom=.21, top=.89, right=.98)
    ax.set_axisbelow(True)
    ax.grid(axis='y', alpha=.22)
    ax.spines[['right', 'top']].set_visible(False)
    ax.set_ylabel('READ latency, p99.99 (µs)')
    ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.0f}'))
    for i, (db, wl, pol) in enumerate(groups):
        for j, case in enumerate(cases):
            x = i + (j - (len(cases) - 1) / 2) * width
            value = values.get((case, pol, db, wl))
            if value is None:
                if (case, pol, db, wl) in planned:
                    ax.annotate('N/A', (x, 0), xytext=(0, 4), textcoords='offset points',
                                ha='center', va='bottom', fontsize=7, color='#555555', rotation=90)
                continue
            _, color, hatch = SCHEMES[case]
            ax.bar(x, value, width * .87, color=color, edgecolor='#444444', linewidth=.7, hatch=hatch)
    ax.set_xlim(-.55, len(groups) - .45)
    ax.set_ylim(0, max(ax.get_ylim()[1], 1))
    ax.set_xticks(range(len(groups)), [dict(POLICIES)[pol] for _, _, pol in groups])
    ax.tick_params(axis='x', length=0)

    # Second and third label rows: workload under each policy pair, database under each workload pair.
    blend = ax.get_xaxis_transform()
    rows = ((2, dict(WORKLOADS), -.11, -.17, 9, '#bbbbbb'),   # (db, workload) spans
            (1, dict(DATABASES), -.21, -.28, 10, '#888888'))  # db spans
    for span, names, text_y, line_y, size, line_color in rows:
        runs = []  # [ident, first index, last index]
        for i, group in enumerate(groups):
            if runs and runs[-1][0] == group[:span]:
                runs[-1][2] = i
            else:
                runs.append([group[:span], i, i])
        for ident, first, last in runs:
            ax.text((first + last) / 2, text_y, names[ident[-1]], transform=blend,
                    ha='center', va='top', fontsize=size)
        for _, _, last in runs[:-1]:
            ax.plot([last + .5] * 2, [0, line_y], transform=blend, color=line_color,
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
    parser.add_argument('-o', '--output', type=Path, help='PNG path (default: SWEEP/result-10a.png)')
    args = parser.parse_args()
    render(args.sweep, args.output or args.sweep / 'result-10a.png')
