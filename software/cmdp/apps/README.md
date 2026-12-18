# CMD-P applications

| Application | Single worker | Thread scaling |
|---|---|---|
| [HNSW search](hnswlib/) | [Figure 13a](../../../scripts/exp-13a/README.md) | [Figure 14a](../../../scripts/exp-14a/README.md) |
| [MERCI embedding reduction](merci_perf_eval/) | [Figure 13b](../../../scripts/exp-13b/README.md) | [Figure 14b](../../../scripts/exp-14b/README.md) |

## Build and test offline

Run from the artifact root.

```sh
bash scripts/setup/cmdp/build-cmdp-apps.sh
python3 -B -m unittest discover -s software/cmdp/tests
```

For hardware measurements, follow [CMD-P setup](../../../scripts/setup/README.md#cmd-p-setup) and use the figure commands above.

Upstream licenses cover [hnswlib](hnswlib/LICENSE) and [MERCI](merci_perf_eval/LICENSE).
