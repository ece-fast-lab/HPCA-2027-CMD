# Reproduce the HPCA 2027 CMD results

Run both phases on SPR4 from the artifact root in a persistent terminal such as tmux. Allow about ten hours plus the reboot. The operator follows the [setup checklist](scripts/setup/README.md) before each phase.

Use one output folder for both commands. Replace `result-rev-a` with `result-rev-b` for a second reviewer. Append `--plan` to preview a command. The launchers request sudo for measurements.

## CMD-C experiments

**SNC-2, CXL node 2 · 103 measurements · 7–8 hours**

```sh
python3 scripts/run_cmdc.py 1 --no-pushover --output-dir result-rev-a
```

| Figure | Measurements | Plotted quantity |
|---|---:|---|
| [9](scripts/exp-9/README.md) | 10 | Redis migration wait count, mean wait time and p99.99 latency |
| [10a](scripts/exp-10a/README.md) | 24 | Memcached and Tarantool read p99.99 across migration policies |
| [10b](scripts/exp-10b/README.md) | 18 | Pooled database p99.99 across Type2 batch sizes |
| [10c](scripts/exp-10c/README.md) | 9 | Graph migration time per successful page |
| [10d](scripts/exp-10d/README.md) | 6 | GUPS throughput and peak rate per seven-second interval, two passes |
| [11](scripts/exp-11/README.md) | 36 | Pooled database p99.99 for UCR-DSA and CMD-C |

**Before CMD-P**, confirm CMD-C finished successfully. Wait for the operator to disable SNC, reboot SPR4 and complete [CMD-P setup](scripts/setup/README.md#cmd-p-setup). Reconnect and return to the artifact root.

## CMD-P experiments

**SNC off, CXL node 1 · 138 cases · about 90 minutes**

```sh
python3 scripts/run_cmdp.py 1 --no-pushover --output-dir result-rev-a
```

| Figure | Cases | Plotted quantity |
|---|---:|---|
| [12a](scripts/exp-12a/README.md) | 30 | Sequential pointer chase, ns per dependent load |
| [12b](scripts/exp-12b/README.md) | 5 | Streaming sum, million additions per second |
| [13a](scripts/exp-13a/README.md) | 40 | HNSW, µs per query |
| [13b](scripts/exp-13b/README.md) | 9 | MERCI, seconds per pass |
| [14a](scripts/exp-14a/README.md) | 27 | HNSW speedup over no prefetch at 1, 2 and 4 threads |
| [14b](scripts/exp-14b/README.md) | 27 | MERCI speedup over no prefetch at 1, 2 and 4 threads |

## Check the results

In each campaign directory printed by the launcher, follow `progress.log` and check that `exit_status` contains `0`. If a run stops, see [tracking and recovery](scripts/setup/README.md#track-stop-or-resume).

Open the 12 plots in `result-rev-a/`. Replace `10d` in the paths below with any panel label from the tables.

| Path | Contents |
|---|---|
| `exp-10d-result.png` | Latest validated plot |
| `exp-10d-data/latest/plot-values.csv` | Values used in the plot |
| `exp-10d-data/latest/iteration-1/raw/` | Link to the original measurements and logs |

Keep the campaign directories and result links together.
