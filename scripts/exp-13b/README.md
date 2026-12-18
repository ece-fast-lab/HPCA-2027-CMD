# Figure 13b · MERCI embedding reduction

Compare how long one worker takes to complete a MERCI embedding reduction on Books, Clothing and Kitchen. Each case runs one timed pass.

| Case | Hardware prefetch | Software prefetch | FPGA push |
|---|---|---|---|
| `none` | Off | Off | Off |
| `hwpf` | On | Off | Off |
| `cmd-p` | Off | Off | Paired 16-ID |

## Run on SPR4

Start at the artifact root. For live runs, follow the [CMD-P setup](../setup/README.md#cmd-p-setup) with SNC off and CXL on node 1.

Preview the 9 cases offline.

```sh
bash scripts/exp-13b/run.sh --plan
```

Run Figure 13b alone (about 3 min).

```sh
sudo bash scripts/exp-13b/run.sh --run
```

For both Figure 13 panels, use `python3 scripts/run_cmdp.py 1 --experiment exp-13 --no-pushover`.

## Results

Seconds per pass (`seconds`). Lower is better.

The standalone run saves `result-13b.png` and `latency.csv` in `results/exp-13b/sweep-*/`. The two-panel command publishes `results/exp-13b-result.png` and `results/exp-13b-data/latest/latency.csv`.

<details>
<summary>Optional runs and replotting</summary>

| Dataset | Queries | Feature lookups | Paired packets per pass |
|---|---:|---:|---:|
| Books | 6,441,413 | 470,031,142 | 3,220,707 |
| Clothing | 825,225 | 67,702,560 | 412,613 |
| Kitchen | 2,248,929 | 115,878,411 | 1,124,465 |

For a smaller run, choose one command.

```sh
sudo bash scripts/exp-13b/run.sh --run --case none
sudo bash scripts/exp-13b/run.sh --run --dataset kitchen --case cmd-p
```

To recheck and replot a sweep, replace `SWEEP_DIRECTORY` with the path to a writable copy of its directory.

```sh
d=SWEEP_DIRECTORY
python3 -B scripts/exp-13b/collect.py "$d"
python3 -B scripts/exp-13b/plot.py "$d" -o "$d/replot-13b.png"
```

</details>
