# Figure 10c · Migration time per page

Compare UCR-1, UCR-512 and CMD-C-512 on three GAPBS graph workloads. Each case uses `static_m5` for promotion and 20 OpenMP workers.

| Benchmark | Packaged graph | Internal trials per invocation |
|---|---|---:|
| BC | Twitter directed graph | 15 |
| BFS | Uniform-random scale 27, degree 15 | 100 |
| CC | Same uniform-random graph | 50 |

## Run on SPR4

Start at the artifact root. For live runs, use the [CMD-C setup](../setup/README.md#cmd-c-setup) with SNC-2 and CXL on node 2.

Preview all nine cases or just connected components with UCR-512.

```sh
bash scripts/exp-10c/run.sh --plan
bash scripts/exp-10c/run.sh --plan --case ucr-512 --benchmark cc
```

Optionally verify the package offline.

```sh
bash scripts/setup/verify.sh
```

Run all cases (about 25–35 minutes). To run one case, add the filters from the second preview.

```sh
sudo bash scripts/exp-10c/run.sh --run --no-pushover
```

## Results

After a full run, open `results/exp-10c-result.png`. Each bar divides total kernel migration-call time by the number of successfully migrated 4 KiB pages. See `migration_call_us_per_page` in `results/exp-10c-data/latest/migration_per_page.csv`.

Redraw the first sweep’s plot.

```sh
bash scripts/exp-10c/run.sh --plot results/exp-10c-data/latest/iteration-1/raw -o replot-10c.png
```
