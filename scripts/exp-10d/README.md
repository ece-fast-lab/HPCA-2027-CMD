# Figure 10d · GUPS hotspot tracking

Compare how quickly UCR-1, UCR-512 and CMD-C-512 recover throughput when the 6 GiB hotspot moves every seven seconds. Each scheme runs twice.

| Setting | Value |
|---|---|
| GUPS | 16 read-only workers on odd CPUs 1–31, 12 GiB total, alternating disjoint 6 GiB halves |
| Timing | 30 s stabilization before launch, 30 s warmup after launch, then 14 intervals of 7 s, 128 s of GUPS per case |
| Placement | GUPS and migration writer on memory nodes 0 and 2, manager on CPU 31 with memory on node 1 |
| Tracking | static_m5 MMIO with `-a 512 -s 1 -l 5 -R 256 -A`, fixed period, promotion from CXL node 2 toward node 0, kernel allocation fallback allowed |
| Reclaim | Demotion enabled, automatic NUMA balancing off, MGLRU disabled during the sweep, new reclaim preparation for each case |
| Pass 1 | CMD-C-512, UCR-512, UCR-1 |
| Pass 2 | UCR-512, UCR-1, CMD-C-512 |

## Run on SPR4

Start at the artifact root. For live runs, use the [CMD-C setup](../setup/README.md#cmd-c-setup) with SNC-2 and CXL on node 2.

GUPS needs 16 GiB free across nodes 0 and 2 after the cache drop. Start with MGLRU at `0x0007`. If the standard migration module is loaded, it must be idle in mode 82 with a 512-page batch.

Preview the six cases and run the offline checks.

```sh
python3 -B scripts/run_cmdc.py 1 --experiment exp-10d --plan
python3 -B software/cmdc/gups/offline_test.py
```

Check the prepared host.

```sh
sudo bash scripts/exp-10d/run.sh --check-campaign
```

When the check passes, run Figure 10d alone (about 17 minutes).

```sh
python3 scripts/run_cmdc.py 1 --experiment exp-10d --no-pushover
```

## Results

Open `results/exp-10d-result.png` for throughput over time and peak throughput per interval. For each interval, the peak plot averages the highest one-second rate from each pass. See `per_second.csv` and `peak_qps.csv` in `results/exp-10d-data/latest/`.

Verify and replay a saved run offline.

```sh
(cd -P results/exp-10d-data/latest && sha256sum --quiet -c SHA256SUMS)
python3 scripts/run_cmdc.py --experiment exp-10d --replay results/exp-10d-data/latest/iteration-1/raw --output-dir figure-10d-replay
```

After an interruption, check `mglru.json`, `final-idle.json` and `cleanup.json` in the raw sweep before [resuming](../setup/README.md#track-stop-or-resume). Confirm that MGLRU was restored and the manager drained. Never force module removal.
