#!/usr/bin/env python3
"""Draw Figure 10c (migration-call time per page for GAPBS graphs) from an exp-10c sweep."""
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
    'type2-both-opt-512': ('Type2-512', '#277469', '\\\\'),
}
BENCHMARKS = (('bc', 'BC'), ('bfs', 'BFS'), ('cc', 'CC'))
FIELD = 'migration_call_us_per_page'


def read_rows(path, delimiter=','):
    with path.open(newline='') as f:
        return list(csv.DictReader(f, delimiter=delimiter))


def load(folder):
    """Return the planned cases and {(case, benchmark): µs per page} from the sweep CSV."""
    planned = {(r['case'], r['benchmark']) for r in read_rows(folder / 'matrix.tsv', '\t')}
    values = {}
    for row in read_rows(folder / 'migration_per_page.csv'):
        key = (row['case'], row['benchmark'])
        if key not in planned or key in values:
            raise ValueError(f'Unexpected or duplicate row {key}')
        value = float(row[FIELD])
        if not (math.isfinite(value) and value > 0):
            raise ValueError(f'Invalid {FIELD} for {key}')
        values[key] = value
    return planned, values


def render(folder, output):
    planned, values = load(folder)
    cases = [c for c in SCHEMES if any(k[0] == c for k in planned)]
    benches = [b for b, _ in BENCHMARKS if any(k[1] == b for k in planned)]
    width = 0.8 / len(cases)

    fig, ax = plt.subplots(figsize=(6, 3.8))
    fig.subplots_adjust(left=.13, bottom=.1, top=.87, right=.98)
    ax.set_axisbelow(True)
    ax.grid(axis='y', alpha=.22)
    ax.spines[['right', 'top']].set_visible(False)
    ax.set_ylabel('Migration time per page (µs)')
    ax.yaxis.set_major_formatter(StrMethodFormatter('{x:,.1f}'))
    for i, bench in enumerate(benches):
        for j, case in enumerate(cases):
            x = i + (j - (len(cases) - 1) / 2) * width
            value = values.get((case, bench))
            if value is None:
                if (case, bench) in planned:
                    ax.annotate('N/A', (x, 0), xytext=(0, 4), textcoords='offset points',
                                ha='center', va='bottom', fontsize=7, color='#555555', rotation=90)
                continue
            _, color, hatch = SCHEMES[case]
            ax.bar(x, value, width * .87, color=color, edgecolor='#444444', linewidth=.7, hatch=hatch)
            ax.annotate(f'{value:.2f}', (x, value), xytext=(0, 2), textcoords='offset points',
                        ha='center', va='bottom', fontsize=7)
    ax.set_xlim(-.55, len(benches) - .45)
    ax.set_ylim(0, max(ax.get_ylim()[1] * 1.05, 1))
    ax.set_xticks(range(len(benches)), [dict(BENCHMARKS)[b] for b in benches])
    ax.tick_params(axis='x', length=0)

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
    parser.add_argument('-o', '--output', type=Path, help='PNG path (default: SWEEP/result-10c.png)')
    args = parser.parse_args()
    render(args.sweep, args.output or args.sweep / 'result-10c.png')
