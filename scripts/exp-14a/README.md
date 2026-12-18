# Figure 14a · HNSW at 1, 2 and 4 threads

Measure HNSW search throughput at 1, 2 and 4 threads. Each case runs 100,000 queries once on a graph of 128-dimensional vectors with M = 32, 48 or 64.

| Case | CPU hardware prefetch | HNSW software prefetch | CMD-P |
|---|---|---|---|
| `none` | Off | Off | Off |
| `hw+sw` | On | On | Off |
| `cmd-p` | Off | Off | On |

CMD-P sends all complete groups of eight at 1 and 2 threads. At 4 threads it starts at neighbor 16 and sends up to three complete groups (`n16-p3`).

## Run on SPR4

Start at the artifact root. For live runs, follow the [CMD-P setup](../setup/README.md#cmd-p-setup) with SNC off and CXL on node 1.

Preview the 27 cases offline.

```sh
bash scripts/exp-14a/run.sh --plan
```

Run Figure 14a alone (about 26 min).

```sh
sudo bash scripts/exp-14a/run.sh --run
```

For both Figure 14 panels, use `python3 scripts/run_cmdp.py 1 --experiment exp-14 --no-pushover`.

## Results

Throughput relative to `none` for the same graph and thread count (`speedup_vs_none`). Higher is better.

The standalone run saves `result-14a.png` and `latency.csv` in `results/exp-14a/sweep-*/`. The two-panel command publishes `results/exp-14a-result.png` and `results/exp-14a-data/latest/latency.csv`.

<details>
<summary>Optional runs and replotting</summary>

| Workers | Policy in the plan | Complete groups sent for each list |
|---|---|---|
| 1T and 2T | `full` | Groups starting at raw slots 0, 8, 16 and so on, including the header slot |
| 4T | `n16-p3` | Neighbors 16–23, 24–31 and 32–39, at most three packets |

The pilot uses M = 32. The M = 48 run includes the matching `none` case. Run one command at a time.

```sh
sudo bash scripts/exp-14a/run.sh --run --pilot
sudo bash scripts/exp-14a/run.sh --run --m 48 --threads 4 --case cmd-p
```

To recheck and replot a sweep, replace `SWEEP_DIRECTORY` with the path to a writable copy of its directory.

```sh
d=SWEEP_DIRECTORY
python3 -B scripts/exp-14a/collect.py "$d"
python3 -B scripts/exp-14a/plot.py "$d" -o "$d/replot-14a.png"
```

</details>
