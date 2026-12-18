#!/usr/bin/env python3
"""Summarize one measured query using the archived timestamp-based skip20 definition."""
import argparse
import csv
import json
import math
import sys
from collections import Counter
from pathlib import Path

from mcd_dsa_profile import validate_ycsb


def records(path):
    with path.open() as stream:
        for line in stream:
            fields = line.strip().split(",")
            if fields[0] in ("READ", "UPDATE", "INSERT"):
                op, stamp, latency = fields
                yield op, int(stamp), float(latency)


def percentile(histogram, percentile_value):
    n = sum(histogram.values())
    pos = (n - 1) * (percentile_value / 100)
    lo, hi = math.floor(pos), math.ceil(pos)
    start = 0
    for value, count in sorted(histogram.items()):
        if start <= lo < start + count:
            lower = value
        if start <= hi < start + count:
            return lower * (1 - (pos - lo)) + value * (pos - lo)
        start += count


def main(folder, workload, pooled=False):
    base = f"workload{workload}_qps55000_Run_0"
    log = folder / (base + ".log")
    validation = validate_ycsb(log, "query", workload)
    (folder / "ycsb_validation.json").write_text(json.dumps(validation, indent=2) + "\n")
    raw = folder / (base + ".raw.log")
    cutoff = min(ts for _, ts, _ in records(raw)) + 20_000
    histograms = {op: Counter() for op in validation["operations"]}
    counts = Counter()
    for op, ts, usec in records(raw):
        counts[op] += 1
        if ts >= cutoff:
            histograms[op][usec] += 1
    if counts != validation["operations"] or not all(histograms.values()):
        raise ValueError("raw samples disagree with completed operations or skip20 is empty")
    lines = log.read_text().splitlines()
    throughput, = {float(line.rsplit(",", 1)[1]) for line in lines if line.startswith("[OVERALL], Throughput(ops/sec),")}
    if pooled:
        combined = Counter()
        for hist in histograms.values():
            combined.update(hist)
        histograms["ALL"] = combined
    with (folder / "latency_skip20.csv").open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["workload", "operation", "samples", "throughput_ops_s", "p99_us", "p99.9_us", "p99.99_us", "p99.999_us"])
        for op, hist in histograms.items():
            writer.writerow([workload, op, sum(hist.values()), throughput,
                             *(f"{percentile(hist, p):.6f}" for p in (99, 99.9, 99.99, 99.999))])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('folder', type=Path)
    cli.add_argument('workload', choices=('au', 'cu'))
    cli.add_argument('--pooled', action='store_true', help='also calculate percentiles across query operations')
    args = cli.parse_args()
    main(args.folder, args.workload, args.pooled)
