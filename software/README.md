# CMD software

See the [AE guide](../AE_README.md) for run commands and the [scripts directory](../scripts/README.md) for individual experiments.

- [CMD-C](cmdc/) contains the [migration module](cmdc/kmods/kmod_batch_mig/), [migration manager](cmdc/m5_manager_userspace/), and [GUPS workload](cmdc/gups/).
- [CMD-P](cmdp/) contains the [buffer modules](cmdp/kmod/), [microbenchmarks](cmdp/benchmark.cpp), and [HNSW and MERCI applications](cmdp/apps/README.md).
- [GAPBS](gapbs/), [YCSB](ycsb/), and [PCM](pcm/) provide graph workloads, database clients, and bandwidth monitoring.
- [Kernel helpers](kernel-helpers/) include binaries for supported kernel releases.
- [Evaluation](evaluation/) and [tests](tests/) cover result processing and offline checks.
- [LLVM](cmdp_llvm/README.md) provides an optional version of Figures 13 and 14.
