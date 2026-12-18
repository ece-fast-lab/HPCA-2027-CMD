# Figure 13a · HNSW search

Compare single-threaded HNSW search latency across five prefetch settings. Each case runs 100,000 queries on one million vectors with 128 or 256 dimensions and M = 16, 32, 48 or 64.

| Case | CPU hardware prefetch | HNSW software prefetch | CMD-P |
|---|---|---|---|
| `none` | Off | Off | Off |
| `hwpf` | On | Off | Off |
| `swpf` | Off | On | Off |
| `hw+sw` | On | On | Off |
| `cmd-p` | Off | Off | On |

## Run on SPR4

Start at the artifact root. For live runs, follow the [CMD-P setup](../setup/README.md#cmd-p-setup) with SNC off and CXL on node 1.

Preview the 40 cases offline.

```sh
bash scripts/exp-13a/run.sh --plan
```

Run Figure 13a alone (about 48 min).

```sh
sudo bash scripts/exp-13a/run.sh --run
```

For both Figure 13 panels, use `python3 scripts/run_cmdp.py 1 --experiment exp-13 --no-pushover`.

## Results

Mean microseconds per query (`us_per_query`). Lower is better.

The standalone run saves `result-13a.png` and `latency.csv` in `results/exp-13a/sweep-*/`. The two-panel command publishes `results/exp-13a-result.png` and `results/exp-13a-data/latest/latency.csv`.

<details>
<summary>Optional runs and replotting</summary>

For a smaller run, choose one command.

```sh
sudo bash scripts/exp-13a/run.sh --run --case none
sudo bash scripts/exp-13a/run.sh --run --dimension 256 --m 64 --case hw+sw
```

To recheck and replot a sweep, replace `SWEEP_DIRECTORY` with the path to a writable copy of its directory.

```sh
d=SWEEP_DIRECTORY
python3 -B scripts/exp-13a/collect.py "$d"
python3 -B scripts/exp-13a/plot.py "$d" -o "$d/replot-13a.png"
```

</details>
