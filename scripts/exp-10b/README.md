# Figure 10b · Type2 batch size and database latency

Compare p99.99 latency at outer migration batches of 64, 256 and 512 pages. Each database runs YCSB-A and YCSB-C with `static_m5` and Type2 mode 82.

| Database | Load on node 2 | Query clients | Policy timing |
|---|---|---|---|
| Redis | Packaged six-million-key RDB | 8 threads, CPUs 19–30 | Start static_m5 10 seconds into the query |
| Memcached | Six-million-record YCSB load | 6 threads, CPUs 25–30 | Start static_m5 five seconds before the query |
| Tarantool | Six-million-record YCSB load into memtx | 8 threads, CPUs 21–30 | Start static_m5 five seconds before the query |

## Run on SPR4

Start at the artifact root. For live runs, use the [CMD-C setup](../setup/README.md#cmd-c-setup) with SNC-2 and CXL on node 2.

Preview all 18 cases or just Memcached with YCSB-C and a 256-page batch.

```sh
bash scripts/exp-10b/run.sh --plan
bash scripts/exp-10b/run.sh --plan --batch 256 --db memcached --workload c
```

Run all cases (about 70–85 minutes). To run one case, add the filters from the second preview.

```sh
sudo bash scripts/exp-10b/run.sh --run --no-pushover
```

## Results

After a full run, open `results/exp-10b-result.png`. The plot excludes the first 20 seconds and pools reads and updates for YCSB-A. YCSB-C uses reads only. See `p99_99_us` in `results/exp-10b-data/latest/p99_99.csv`.

Redraw the first sweep’s plot. Append `--metric read` to match [Figure 10a](../exp-10a/README.md).

```sh
python3 -B scripts/exp-10b/plot.py results/exp-10b-data/latest/iteration-1/raw -o replot-10b.png
```
