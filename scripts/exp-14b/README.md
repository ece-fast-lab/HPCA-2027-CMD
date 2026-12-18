# Figure 14b · MERCI at 1, 2 and 4 threads

Compare MERCI throughput at 1, 2 and 4 threads with no prefetch (`none`), CPU hardware prefetch (`hwpf`) or paired 16-ID hints (`cmd-p`). Each case runs one timed pass.

| Dataset | Queries per pass | Feature lookups per pass |
|---|---:|---:|
| Books | 6,441,413 | 470,031,142 |
| Clothing | 825,225 | 67,702,560 |
| Kitchen | 2,248,929 | 115,878,411 |

## Run on SPR4

Start at the artifact root. For live runs, follow the [CMD-P setup](../setup/README.md#cmd-p-setup) with SNC off and CXL on node 1.

Preview the 27 cases offline.

```sh
bash scripts/exp-14b/run.sh --plan
```

Run Figure 14b alone (about 8 min).

```sh
sudo bash scripts/exp-14b/run.sh --run
```

For both Figure 14 panels, use `python3 scripts/run_cmdp.py 1 --experiment exp-14 --no-pushover`.

## Results

Throughput relative to `none` for the same dataset and thread count (`speedup_vs_none`). Higher is better.

The standalone run saves `result-14b.png` and `latency.csv` in `results/exp-14b/sweep-*/`. The two-panel command publishes `results/exp-14b-result.png` and `results/exp-14b-data/latest/latency.csv`.

<details>
<summary>Optional runs and replotting</summary>

The pilot uses Kitchen. The Books run includes matching `none` cases. Use `--merci-passes 10` only for a ten-pass comparison. Run one command at a time.

```sh
sudo bash scripts/exp-14b/run.sh --run --pilot
sudo bash scripts/exp-14b/run.sh --run --dataset books --threads 2 4 --case cmd-p
sudo bash scripts/exp-14b/run.sh --run --merci-passes 10
```

To recheck and replot a sweep, replace `SWEEP_DIRECTORY` with the path to a writable copy of its directory.

```sh
d=SWEEP_DIRECTORY
python3 -B scripts/exp-14b/collect.py "$d"
python3 -B scripts/exp-14b/plot.py "$d" -o "$d/replot-14b.png"
```

</details>
