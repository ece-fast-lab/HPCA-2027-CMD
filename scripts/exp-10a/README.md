# Figure 10a · Memcached and Tarantool read latency

Compare p99.99 read latency when DAMON or `static_m5` selects hot pages for promotion. Both databases run YCSB-A and YCSB-C.

| Migration configuration | Copy backend | Kernel mode | Outer pages |
|---|---|---:|---:|
| `ucr-1` | Ordinary CPU migration | 0 | 1 |
| `ucr-512` | Ordinary CPU migration | 0 | 512 |
| `type2-512-both-opt` | Type2 CSR copy with split unmap and pipelined remap | 82 | 512 |

## Run on SPR4

Start at the artifact root. For live runs, use the [CMD-C setup](../setup/README.md#cmd-c-setup) with SNC-2 and CXL on node 2.

Preview the 24 cases.

```sh
bash scripts/exp-10a/run.sh --plan
```

Run all cases (about 90–105 minutes).

```sh
sudo bash scripts/exp-10a/run.sh --run --no-pushover
```

Or run just Memcached with DAMON, Type2 and YCSB-A.

```sh
sudo bash scripts/exp-10a/run.sh --run --no-pushover --case type2-512-both-opt --policy damon --db memcached --workload a
```

## Results

After a full run, open `results/exp-10a-result.png`. The bars show **reads only**, excluding the first 20 seconds. See `read_p99_99_us` in `results/exp-10a-data/latest/p99_99.csv`.

Redraw the first sweep’s plot.

```sh
python3 -B scripts/exp-10a/plot.py results/exp-10a-data/latest/iteration-1/raw -o replot-10a.png
```
