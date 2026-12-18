# Figure 12a · Sequential pointer chasing

Measure the time to follow a chain of pointers, one per 64-byte cache line. Test 16, 32, 64, 128, 256 and 512 MiB with each configuration.

| Memory | No prefetch | CPU hardware prefetch | CMD-P |
|---|---|---|---|
| Local DRAM | `local` | `local-hwpf` | — |
| CXL | `cxl` | `cxl-hwpf` | `cxl-cmdp` |

## Run on SPR4

Start at the artifact root. For live runs, follow the [CMD-P setup](../setup/README.md#cmd-p-setup) with SNC off and CXL on node 1.

Preview the 30 cases offline.

```sh
bash scripts/exp-12a/run.sh --plan
```

Run Figure 12a alone (about 2 min 32 s).

```sh
sudo bash scripts/exp-12a/run.sh --run --receipt assets/cmdp/fid1.programmer.json
```

For both Figure 12 panels, use `python3 scripts/run_cmdp.py 1 --experiment exp-12 --no-pushover`.

## Results

Mean nanoseconds per dependent load (`ns_per_chase`) over five samples. Lower is better.

The standalone run saves `result-12a.png` and `latency.csv` in `results/exp-12a/sweep-*/`. The two-panel command publishes `results/exp-12a-result.png` and `results/exp-12a-data/latest/latency.csv`.

<details>
<summary>Optional runs and replotting</summary>

Run CMD-P at 512 MiB only.

```sh
sudo bash scripts/exp-12a/run.sh --run --case cxl-cmdp --size-mib 512 --receipt assets/cmdp/fid1.programmer.json
```

To recheck and replot a sweep, replace `SWEEP_DIRECTORY` with the path to a writable copy of its directory.

```sh
d=SWEEP_DIRECTORY
python3 -B scripts/exp-12a/collect.py "$d"
bash scripts/exp-12a/run.sh --plot "$d" -o "$d/replot-12a.png"
```

</details>
