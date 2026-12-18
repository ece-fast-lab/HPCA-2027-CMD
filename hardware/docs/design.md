# Hardware sources and simulation suites

Use the [simulation commands](../README.md#run-the-cmd-p-simulations) from the artifact root. Choose a suite with `--suite` or run a [named test](../simulation/cases.txt) with `--case`.

```sh
python3 hardware/simulation/run.py --suite unit
python3 hardware/simulation/run.py --case RUN_ATC_HIT_LATENCY
```

| Suite | Cases | Checks |
|---|---:|---|
| `unit` | 12 | Engine reset, range checks, ID reuse and responses |
| `integration` | 9 | Host pass-through, both engines and out-of-order replies |
| `atc` | 27 | Address translation, packet formats, flushes, counters and credits |
| `axi` | 21 | Shared ports, request arbitration, routing and read limits |

## Locate the RTL

| Function | Source |
|---|---|
| Top-level connections | [Type2 wrapper](../hardware/ed_top_wrapper_typ2.sv) |
| CMD-C page copy | [Hot page push](../hardware/common/hot_page_push/hot_page_push.sv) |
| CMD-P hint packets | [Decoder](../hardware/common/prefetch/wppp_hint_snoop.sv) |
| CMD-P address translation | [Translation stage](../hardware/common/prefetch/wppp_translation_stage.sv) and [ATC configuration](../hardware/common/prefetch/wppp_atc_config.sv) |
| CMD-P line transfers | [Push engine](../hardware/common/prefetch/wpprefetch_rw_pipe_v2.sv) |
| Shared memory ports | [AXI arbiters](../hardware/common/axi_arbiter/axi_arbiter.sv) |

## Check the translation model

Use the [register reference](registers.md) for packet formats, counter checks and the flush sequence. Keep data read-only and mappings fixed until outstanding transfers drain.

| Parameter | Expected value |
|---|---|
| Translation | One page-aligned offset, `PA = VA − CSR 66` |
| Fragment boundary | 4 KiB |
| ATC | 4 banks × 16,384 sets × 8 ways, covering 2 GiB |
| Warm hit | 9 cycles from lookup acceptance to acceptance by a ready engine |
| Pending misses | 32 sets × 8 ways |
| Fill | 440 modeled cycles plus one RAM write cycle |
| Shared read limit | 480 outstanding reads per port |

The model uses an offset in place of host page walks or PCIe ATS. Missed fragments are discarded. Use the Quartus timing report for physical timing.
