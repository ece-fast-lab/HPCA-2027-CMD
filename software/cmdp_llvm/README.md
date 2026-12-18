# Optional LLVM experiments

Run HNSW and MERCI with LLVM for Figures 13 and 14. The [AE guide](../../AE_README.md) uses the manual implementation.

LLVM checks that the issuing thread and its callees leave the annotated region read-only during the marked phase. The application must exclude other writers.

## Run from the artifact root

The LLVM build also needs CMake, Clang 14 and LLVM 14 development tools. Preview the plan or check answers and hint packets in DRAM.

```sh
python3 scripts/run_cmdp_llvm.py --plan
python3 scripts/run_cmdp_llvm.py --offline
```

After [CMD-P setup](../../scripts/setup/README.md#cmd-p-setup), run all 103 cases once.

```sh
python3 scripts/run_cmdp_llvm.py 1
```

Results go to `results/cmdp-llvm/`. Use `--output-dir` to choose a separate folder.

<details>
<summary>Individual figures, replay and recovery</summary>

| Application | Single worker | Thread scaling |
|---|---:|---:|
| HNSW | 13a · 40 cases | 14a · 27 cases |
| MERCI | 13b · 9 cases | 14b · 27 cases |

```sh
python3 scripts/run_cmdp_llvm.py 1 --experiment exp-13
python3 scripts/run_cmdp_llvm.py 1 --experiment exp-14b --dataset kitchen --threads 4
python3 scripts/run_cmdp_llvm.py --experiment exp-13a --replay SWEEP_DIRECTORY --output-dir llvm-replay
```

Filtered runs save raw data only. For replay, replace `SWEEP_DIRECTORY` with a complete panel’s sweep folder.

Use the launcher’s campaign folder for `CAMPAIGN_DIRECTORY`. To pause between cases, create `STOP` there. After the launcher stops, move `STOP` aside. On the same boot, repeat the command with `--resume-campaign CAMPAIGN_DIRECTORY`.

</details>
