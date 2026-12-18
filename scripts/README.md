# CMD experiment scripts

See the [AE guide](../AE_README.md) for the reviewer commands.

- [run_cmdc.py](run_cmdc.py) runs the page migration experiments in Figures 9–11.
- [run_cmdp.py](run_cmdp.py) runs the prefetching experiments in Figures 12–14.
- Each `exp-*` folder contains the scripts and README for one figure or panel.
- [setup/](setup/README.md) contains the platform setup and verification scripts.
- [run_cmdp_llvm.py](run_cmdp_llvm.py) runs the optional LLVM variants of Figures 13 and 14.

<details>
<summary>Estimated runtime by figure</summary>

Times cover one iteration on a prepared SPR4.

| Figure | Cases | Approximate time |
|---|---:|---:|
| [9](exp-9/README.md) | 10 | 41–55 min |
| [10a](exp-10a/README.md) | 24 | 90–105 min |
| [10b](exp-10b/README.md) | 18 | 70–85 min |
| [10c](exp-10c/README.md) | 9 | 25–35 min |
| [10d](exp-10d/README.md) | 6 | 17 min |
| [11](exp-11/README.md) | 36 | 145–170 min |
| [12a](exp-12a/README.md) | 30 | 2 min 32 s |
| [12b](exp-12b/README.md) | 5 | 40 s |
| [13a](exp-13a/README.md) | 40 | 48 min |
| [13b](exp-13b/README.md) | 9 | 3 min |
| [14a](exp-14a/README.md) | 27 | 26 min |
| [14b](exp-14b/README.md) | 27 | 8 min |

</details>
