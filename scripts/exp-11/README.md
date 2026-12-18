# Figure 11 · UCR-DSA and CMD-C

The [CMD-C campaign](../../AE_README.md#cmd-c-experiments) runs 36 cases. Redis, Memcached and Tarantool each run YCSB-A and YCSB-C at migration batches of 64, 256 and 512 pages with both backends.

| Backend | Mode | Copy and remap |
|---|---:|---|
| UCR-DSA | 4 | One group for eligible 4 KiB anonymous promotions per outer batch. Remap waits for completion and DSA cleanup. |
| CMD-C | 82 | Split unmap and asynchronous Type2 copy. Groups of 32 pages allow remap to overlap later copies. The default Type2 mask is 3 for A+B. |

Both backends use static_m5 with `-a 1024 -s 10 -l 5 -R 32 -A`. The manager runs on CPU 31 with memory bound to node 1 and a fixed sampling period. It promotes from CXL node 2 to DRAM node 0.

Each client targets 55,000 operations per second for six million operations. Redis and Tarantool use eight client threads. Memcached uses six. YCSB-A uses equal shares of reads and updates. YCSB-C uses reads only.

## Preview or run

Start at the artifact root. The first two commands preview the full sweep and one case. The last command runs Figure 11 alone on a [prepared SPR4](../setup/README.md#cmd-c-setup).

```sh
python3 scripts/run_cmdc.py --experiment exp-11 --plan
python3 scripts/run_cmdc.py --experiment exp-11 --backend ucr-dsa --db redis --batch 256 --workload a --plan
python3 scripts/run_cmdc.py 1 --experiment exp-11 --no-pushover --output-dir result-rev-a
```

## Read the result

Open `exp-11-result.png` in the selected output directory. Each bar shows the pooled p99.99 latency in microseconds after dropping the first 20 seconds. YCSB-A pools reads and updates before computing the percentile. Under `exp-11-data/latest/`, `summary.csv` separates operations and `pooled.csv` contains the combined values.
