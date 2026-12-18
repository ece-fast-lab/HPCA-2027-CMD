# Linux 6.11 for CMD

Both phases use `6.11.0-mig-offload-no-dbg-snc-type2-ab`. On the prepared host, follow the [AE guide](../AE_README.md).

## Rebuild on a development host

From the artifact root, prepare the source and compile with [spr4.config](spr4.config).

```sh
bash kernel/build-kernel.sh --source
bash kernel/build-kernel.sh --compile
```

The [build script](build-kernel.sh) fetches Linux v6.11 into `build/linux/` if needed, applies the [release patch](linux-v6.11-e9c781706-release.patch) and checks the resulting tree. Find the image at `build/kernel/arch/x86/boot/bzImage`. The operator handles installation and boot selection.

To verify the [ordered series](series) instead, start with a fresh checkout and run `bash kernel/build-kernel.sh --source --series`. Use the complete series for evaluation.

## Experiment settings

The launchers select `/proc/cxl_offload_mode` and the outer batch size. For mode 82 they set `/proc/type2_migrate_opts` to `3` (A+B). Split-phase remap and streaming remap share bit 6.

| Mode | Copy | Unmap | Remap | Use |
|---:|---|---|---|---|
| 0 | CPU | Ordinary | Per page | UCR-1 and UCR-512 |
| 4 | Intel DSA | Ordinary | After the whole batch | Figure 11 UCR-DSA |
| 16 | CPU | Split | Per page | Figure 9 unmap only |
| 66 | Type2 | Ordinary | By completion group | Figure 9 remap only |
| 82 | Type2 | Split | By completion group | CMD-C with both optimizations |

<details>
<summary>Patch guide and source identifiers</summary>

| Patch | Component |
|---|---|
| [01](patches/0001-migration-infrastructure.patch) | Migration controls, DAMON, M5 and counters |
| [02](patches/0002-split-phase-unmap.patch) | Split-phase unmap in `migrate_folio_unmap_prep()` and `migrate_folio_unmap_fast()` |
| [03](patches/0003-split-phase-remap-cpu.patch) | Separate copy and remap passes, CPU backend |
| [04](patches/0004-streaming-remap.patch) | Streaming remap in `sliced_remap()` and `migrate_copy_wait()` |
| [05](patches/0005-legacy-slicing.patch) | Unmap slicing |
| [06](patches/0006-type2-copy.patch) | Type2 copy and 32-page completion groups |
| [07](patches/0007-intel-dsa-copy.patch) | Intel DSA provider and work queues |
| [08](patches/0008-dsa-early-preparation.patch) | DSA resource reservation and destination mapping before unmap |
| [09](patches/0009-ucr-dsa-whole-batch.patch) | UCR-DSA whole-batch copy |
| [10](patches/0010-cxl-buffer-node.patch) | `/proc/cxl_buffer_node` selector for CMD-C (2) and CMD-P (1) |
| [11](patches/0011-type2-ab.patch) | Deferred source release (A) and reduced profiling (B) |

Additional modes include CPU copy with a separate remap pass (64 and 80) and DSA with streaming remap (84).

| Source | Git identifier |
|---|---|
| Linux v6.11 | `98f7e32f20d28ec452afb208f9cffc08448a2652` |
| Type2 A+B commit | `e9c78170673b6faacf927a08b3c05b315bf63cf9` |
| [Patched Linux tree](series.trees) | `23f271f26759aa87648dace3c6d915a9e8b0c146` |

</details>
