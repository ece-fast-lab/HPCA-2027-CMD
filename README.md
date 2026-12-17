# CMD · Don’t Wait! Let CXL Deliver the Data for You

HPCA 2027 artifact evaluation on SPR4

**[Start here to reproduce Figures 9–14](scripts/README.md)**. There is one command for CMD-C and one for CMD-P. The operator prepares SPR4 and changes the NUMA topology between campaigns.

| Resource | Contents |
|---|---|
| [Reviewer instructions](scripts/README.md) | Commands, expected times and where to find each plot and CSV |
| [Detailed procedures](scripts/TEST.md) | Setup, workloads, experiment matrices, validation, recovery and offline replay |
| [CMD-C launcher](scripts/run_cmdc.py) and [CMD-P launcher](scripts/run_cmdp.py) | Figures 9–11 on SNC-2 and Figures 12–14 with SNC disabled |
| [Linux kernel](kernel/README.md) | Linux 6.11 Type2 release, [single patch](kernel/linux-v6.11-e9c781706-release.patch), [ordered series](kernel/series), optimization guide and runtime modes |
| [Software](scripts/lib/) | [Migration workloads](scripts/lib/testing_scripts/), [M5 manager](scripts/lib/software/), [CMD-P benchmarks](scripts/lib/cmdp/) and [applications](scripts/lib/cmdp/apps/README.md) |
| [Inputs](assets/) | [YCSB](assets/ycsb/), [GAPBS](assets/gapbs/), [HNSW and MERCI](assets/cmdp/README.md), PCM and [prebuilt helpers](assets/kernel-helpers/) |
| [Operator setup](scripts/setup/) | [CMD-P setup](scripts/TEST.md#cmd-p-setup), [integrity checks](scripts/setup/verify.sh) and [kernel configuration](scripts/setup/spr4.config) |

The host uses an Intel Agilex I-Series R1BES FPGA. The operator supplies and programs the appropriate image before each campaign. See [CMD-C preparation](scripts/TEST.md#system-preparation) and the [CMD-P FID1 programming receipt](scripts/exp-14/fid1.programmer.json). The receipt identifies the image. FPGA project files and bitstreams are outside this package.
