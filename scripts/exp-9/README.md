# Figure 9 · Redis latency during page migration

Compare five migration schemes on Redis with YCSB-A (reads and updates) and YCSB-C (reads only).

| Configuration | Kernel mode | Outer pages | Behavior on the packaged kernel |
|---|---:|---:|---|
| UCR-1 | 0 | 1 | Ordinary CPU copy |
| UCR-512 | 0 | 512 | Ordinary CPU copy |
| CPU split unmap | 16 | 512 | Prepare folios, run the separate unmap pass, flush the TLB, then copy on the CPU and remap. |
| Type2, remap optimization only | 66 | 512 | Ordinary unmap, followed by Type2 copy with pipelined remap |
| Type2, both optimizations | 82 | 512 | Split unmap, followed by Type2 copy with pipelined remap |

## Run on SPR4

Start at the artifact root. For live runs, use the [CMD-C setup](../setup/README.md#cmd-c-setup) with SNC-2 and CXL on node 2.

Preview all ten cases.

```sh
bash scripts/exp-9/run.sh --plan
```

Run all ten cases (about 41–55 minutes).

```sh
sudo bash scripts/exp-9/run.sh --run --no-pushover
```

Or run just CPU split unmap with YCSB-A.

```sh
sudo bash scripts/exp-9/run.sh --run --no-pushover --case cpu-unmap-512 --workload au
```

## Results

After a full run, open `results/exp-9-result.png` for the migration wait count, mean wait time and p99.99 request latency. Only request latency excludes the first 20 seconds. The underlying CSVs are in `results/exp-9-data/latest/`.

To regenerate the three individual plots, replace `RESULTS_DIRECTORY` with a writable sweep folder containing `matrix.tsv`.

```sh
bash scripts/exp-9/run.sh --plot RESULTS_DIRECTORY
```
