# Prepare SPR4 for CMD experiments

For run commands and results, see the [AE guide](../../AE_README.md). Run these checks from the artifact root on a dedicated SPR4. Live runs change host settings and may clear the kernel log.

## Offline checks

```sh
bash scripts/setup/verify.sh
python3 scripts/run_cmdc.py 1 --plan
python3 scripts/run_cmdp.py 1 --plan
```

## System preparation

Use the [Type2 A+B kernel](../../kernel/README.md) (`6.11.0-mig-offload-no-dbg-snc-type2-ab`). Check the kernel, topology and available space after each boot.

```sh
uname -r
cat /proc/cmdline
numactl --hardware
df -h . /
```

## CMD-C setup

- Enable SNC-2. CPUs 0–15 belong to node 0, CPUs 16–31 to node 1, and CXL to node 2.
- Load the Type2 tracking and copy image. Use `memmap=241G!4G` as the only `memmap` entry.
- Check that `/proc/cxl_buffer_node` reads `2` and `/sys/kernel/mm/lru_gen/enabled` reads `0x0007`.

```sh
sudo bash scripts/setup/build-helpers.sh
sudo bash scripts/setup/system.sh --backend type2 --batch 512 --inspect
sudo bash scripts/setup/system.sh --backend ucr-dsa --batch 64 --inspect
```

Check that both reports show `preflight_passed` as true. The `readiness.ready` field checks the currently active configuration. The launcher applies each mode and batch before measuring it.

<details>
<summary>If inspection reports <code>reset_confirmation_required</code> as true</summary>

**Proceed only if FPGA CSR and HAPB reset together and tracking has stayed off since.** If unsure, arrange a shared reset first.

```sh
sudo bash scripts/setup/system.sh --backend type2 --batch 512 --apply --shared-reset-confirmed
sudo bash scripts/setup/system.sh --backend type2 --batch 512 --inspect
```

Check that `hardware_before.reset_confirmation_required` is now false.

</details>

Check Figure 10d readiness.

```sh
sudo bash scripts/exp-10d/run.sh --check-campaign
```

## CMD-P setup

- Disable SNC and reboot. Verify CPUs 0–31 on node 0 and CXL on node 1.
- Stop other FPGA users. Check that `/proc/cxl_migrate_mode` and `/proc/cxl_offload_mode` both read `0`. Confirm the FPGA runs [FID1 RTL `057af6f`](../../assets/cmdp/fid1.programmer.json).

```sh
sudo bash scripts/setup/cmdp-system.sh --inspect
```

## Track, stop or resume

Use the directory printed by the launcher for `CAMPAIGN_DIRECTORY`.

- **Track** progress in `progress.log`. Success writes `0` to `exit_status`. For failures, check the latest `attempt-*.log`.
- **Pause** between sweeps by creating an empty `STOP` file. Wait for exit status `75`.
- **Resume** on the same boot. Move `STOP` aside and repeat the original command with `--resume-campaign CAMPAIGN_DIRECTORY`. After an interrupted GUPS run, check [Figure 10d cleanup](../exp-10d/README.md) first. Start fresh after a reboot.
