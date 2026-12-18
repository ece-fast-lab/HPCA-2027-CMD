# Figure 12b · Streaming sum

Measure how fast one worker sums a 1 GiB array of 64-bit values.

| Memory | No prefetch | CPU hardware prefetch | CMD-P |
|---|---|---|---|
| Local DRAM | `local` | `local-hwpf` | — |
| CXL | `cxl` | `cxl-hwpf` | `cxl-cmdp` |

## Run on SPR4

Start at the artifact root. For live runs, follow the [CMD-P setup](../setup/README.md#cmd-p-setup) with SNC off and CXL on node 1.

Preview the 5 cases offline.

```sh
bash scripts/exp-12b/run.sh --plan
```

Run Figure 12b alone (about 40 s).

```sh
sudo bash scripts/exp-12b/run.sh --run --receipt assets/cmdp/fid1.programmer.json
```

For both Figure 12 panels, use `python3 scripts/run_cmdp.py 1 --experiment exp-12 --no-pushover`.

## Results

Mean throughput in millions of additions per second (`mops_s`) over five samples. Higher is better.

The standalone run saves `result-12b.png` and `throughput.csv` in `results/exp-12b/sweep-*/`. The two-panel command publishes `results/exp-12b-result.png` and `results/exp-12b-data/latest/throughput.csv`.

<details>
<summary>Optional runs and replotting</summary>

Run CXL with CPU hardware prefetch only.

```sh
sudo bash scripts/exp-12b/run.sh --run --case cxl-hwpf --receipt assets/cmdp/fid1.programmer.json
```

To recheck and replot a sweep, replace `SWEEP_DIRECTORY` with the path to a writable copy of its directory.

```sh
d=SWEEP_DIRECTORY
python3 -B scripts/exp-12b/collect.py "$d"
bash scripts/exp-12b/run.sh --plot "$d" -o "$d/replot-12b.png"
```

</details>
