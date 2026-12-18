# CMD-P register reference

For the AE runs, use the [setup scripts](../../scripts/setup/README.md#cmd-p-setup). For RTL checks, use 64-bit accesses at byte offset `8 × CSR index`. The CSR block runs at 125 MHz and the push path at 400 MHz.

## Changing the mapping or packet format

1. Stop senders, clear bit 31 of CSR 60 and wait for outstanding transfers
   to drain. Confirm CSR 68 shows `ready=1`, `flush_busy=0` and
   `flush_complete=1` before requesting a new flush.
2. Program the physical window in CSRs 10 and 16, the hint page in CSR 64
   and the page-aligned translation offset in CSR 66. Hold the mapping stable
   across the clock boundary. Software must keep the data read-only and the
   mapping fixed until all reads and writes finish.
3. For feature IDs, check CSR 105, program CSRs 106 and 107, then set bit 0
   of CSR 105. For address/count packets, clear that bit. Read back the
   settings. Hardware ignores writes to 105–107 while admission is enabled.
4. Write one to CSR 67 bit 0. Serialize requests. Observe `flush_busy=1` or
   `flush_complete=0` in CSR 68 to confirm acceptance before waiting for
   `flush_busy=0`, `ready=1` and `flush_complete=1`.
5. Use bounded waits. If a transition is missed or a wait times out, keep
   admission disabled. Enable CSR 60 bit 31 only after the full handshake.

A flush takes 16,384 fast clock cycles (40.96 µs at 400 MHz). It cancels pending translations and upstream hints. Verify downstream completion separately.

## Address and count packets

Clear CSR 105 bit 0. Pack eight little-endian 64-bit words per 64-byte packet. Encode each word as `(va << 16) | count`. Use a 64-byte-aligned 48-bit virtual address and 1–65,535 cache lines. Keep the exclusive end at or below 2^48. Pad unused slots with address zero.

## Feature ID packets (FID1)

Check for `0x46494431` in CSR 105 bits 63–32. Set the row-zero virtual address in CSR 106. In CSR 107, set the inclusive maximum ID in bits 63–32 and the row length in cache lines in bits 31–0. Allocate rows zero through the maximum ID. Enable CSR 105 bit 0 with admission disabled.

Pack sixteen little-endian 32-bit IDs per 64-byte packet. Place one MERCI query in slots 0–7 and the next in slots 8–15. Pad unused slots with zeros, including the upper half of an odd final pair. Preserve duplicate IDs.

```text
VA = CSR106 + uint64(id) * lines * 64
PA = VA - CSR66
```

Check CSR 75 for invalid IDs, configuration errors and out-of-range addresses.

## Check packet and port counts

Read the counters before and after the workload. Wait for the queues to drain and readings to stabilize over several snapshots. Use unsigned 64-bit differences modulo 2^64. Counters survive an ATC flush.

| Check | Expected result |
|---|---|
| Accepted packets | `Δ96 = Δ92 + Δ97`. Compare `Δ96` with the host packet count. |
| Unpaired address handshakes | `Δ104 = 0` |
| Snoop occupancy | `Δ89 = 16 × Δ92` for FID1 alone or `8 × Δ92` for address/count packets alone |
| Drops | Check `Δ97` for whole packets and `Δ76` for decoded hints. |
| Physical write transfers | With no HPPB or address-list writes, `Δ98 + Δ101 = Δ63`. |

CSRs 62, 63 and 69–104 share a snapshot. Samples can span updates. Poll CSR 68 separately for the flush handshake. Write transfers alone do not establish response completion or CPU cache residency.

## CSR 95 diagnostics

After reset, wait for the first snapshot and check for `0x5750010249000000` on a quiet device. Check the FID1 signature separately in CSR 105.

| Bits | Meaning |
| --- | --- |
| 63:48 | Magic `0x5750` |
| 47:40 | Diagnostic format version 1 |
| 39:32 | Coverage in GiB, currently 2 |
| 31:28 | Number of banks, currently 4 |
| 27:24 | Warm hit cycles from accepted lookup to ready engine |
| 23, 22 | Sticky credit fault, port 1 then port 0 |
| 21, 20 | Sticky WPPP return without a live ID, port 1 then port 0 |
| 19:10 | Port 1 outstanding reads, normally 0–480 |
| 9:0 | Port 0 outstanding reads, normally 0–480 |

Check both ports for outstanding WPPP, HPPB and address-list reads. Sticky faults persist until AXI reset. Stop traffic, drain writes and compare repeated readings of CSRs 62, 63 and 86–88. A zero read count alone cannot confirm write completion.

## Status fields

### Live status (CSR 68)

| Bits | Name | Meaning |
| ---: | --- | --- |
| 0 | `ready` | One when no cache sweep is active and lookups may proceed. |
| 1 | `flush_busy` | One while the 16,384-row POR or CSR sweep is active. |
| 2 | `flush_complete` | Set on sweep completion and cleared when the next request reaches the ATC. |
| 16:8 | `mshr_occupancy` | Current number of valid MSHR entries, 0 through 256. |
| 32:24 | `mshr_high_water` | Highest MSHR occupancy observed since power-on reset. |
| all others | Reserved | Read as zero in the current implementation. |

### Miss tracking snapshot (CSR 85)

| Bits | Name | Meaning |
| ---: | --- | --- |
| 8:0 | `mshr_occupancy` | Snapshot of current MSHR occupancy. |
| 40:32 | `mshr_high_water` | Snapshot of the lifetime high-water mark. |
| all others | Reserved | Zero. |

<details>
<summary>Full register map</summary>

## Address and control registers

| Index | Name | Relationship to the ATC |
| ---: | --- | --- |
| 10 | `CXL_START_PA` | Start of the permitted translated-PA push range. |
| 16 | `CSR_ADDR_UB` | Size of that range. The guard accepts the half-open interval `[CXL_START_PA, CXL_START_PA + CSR_ADDR_UB)`. |
| 60 | `PREFETCH_INTERVAL` | Bit 31 enables WPPP hint admission. |
| 64 | `HINT_MECH_ADDR` | Identifies the 4 KiB host hint page. |

## Translation, credits and hint registers

| Index | Byte offset | Name | Direction / access | Purpose |
| ---: | ---: | --- | --- | --- |
| 7 | `0x038` | `HPFN_OVERFLOW_COUNT` | Output, RO | Full 64-bit PFN buffer overflow count. CSR 6 keeps the low 16 bits at [63:48] and the write index at [41:32]. |
| 62 | `0x1f0` | `PREFETCH_ABORT_COUNT` | Output, RO | Sum of both engines’ rejected fragment remainders and matched error responses. |
| 63 | `0x1f8` | `PREFETCH_OK_COUNT` | Output, RO | Sum of both engines’ accepted W beats. Successful completion on B is separate. |
| 66 | `0x210` | `WPPP_ATC_TRANSLATION_OFFSET` | Input, RW | Constant byte offset used as `PA = VA - offset`. Bits `[51:0]` are used. Bits `[63:52]` must be zero and bits `[11:0]` must be zero for 4 KiB alignment. Software must keep the value stable while WPPP is active and flush the ATC after changing it. |
| 67 | `0x218` | `WPPP_ATC_FLUSH` | Input, write-one event | Writing one to bit 0, with byte lane 0 enabled, requests a full ATC flush. The register reads as zero. One request toggles the CSR-domain event bit. Do not issue another request until the current flush completes. |
| 68 | `0x220` | `WPPP_ATC_STATUS` | Output, RO | ATC readiness, flush state, and live MSHR occupancy. See [status fields](#status-fields). |
| 69 | `0x228` | `WPPP_ATC_HIT_COUNT` | Output, RO | Number of page-fragment lookups that hit. |
| 70 | `0x230` | `WPPP_ATC_MISS_COUNT` | Output, RO | Number of page-fragment lookups that miss. Every miss is counted, including coalesced and dropped misses. |
| 71 | `0x238` | `WPPP_ATC_COALESCED_MISS_COUNT` | Output, RO | Misses matching the same VPN in an MSHR or an accepted fill awaiting RAM commit. They are dropped and share that insertion. |
| 72 | `0x240` | `WPPP_ATC_UNIQUE_MISS_COUNT` | Output, RO | Misses that successfully allocated a new MSHR and timer slot. |
| 73 | `0x248` | `WPPP_ATC_INSERTION_COUNT` | Output, RO | Translation-cache writes that committed after modeled translation service. |
| 74 | `0x250` | `WPPP_ATC_PA_REJECT_COUNT` | Output, RO | Fragments rejected by the PA guard, plus translations rejected for an unaligned/overwide offset or subtraction underflow. |
| 75 | `0x258` | `WPPP_ATC_INVALID_HINT_COUNT` | Output, RO | Malformed hints include an unaligned or out-of-width VA, zero count for a nonzero address, or a range extending above 2^48. In FID1 mode also counts nonzero IDs with invalid configuration or outside the table bound. |
| 76 | `0x260` | `WPPP_ATC_DECODED_FIFO_DROP_COUNT` | Output, RO | Decoded hints rejected at the 32-entry ATC ingress FIFO. |
| 77 | `0x268` | `WPPP_ATC_MSHR_ADMISSION_DROP_COUNT` | Output, RO | Unique misses dropped with all eight ways of the selected MSHR set occupied. |
| 78 | `0x270` | `WPPP_ATC_TIMER_DROP_COUNT` | Output, RO | Unique misses dropped at an unavailable timer slot. Service delay is 440 cycles. |
| 79 | `0x278` | `WPPP_ATC_FLUSH_HINT_DROP_COUNT` | Output, RO | Queued, active, or newly arriving pre-WPPP hint records discarded by a CSR flush. |
| 80 | `0x280` | `WPPP_ATC_MSHR_FLUSH_CANCEL_COUNT` | Output, RO | In-flight unique translations canceled by a CSR flush. |
| 81 | `0x288` | `WPPP_ATC_DECODED_FIFO_FULL_CYCLES` | Output, RO | 400 MHz cycles during which the decoded-hint FIFO reported full. |
| 82 | `0x290` | `WPPP_ATC_TIMER_FULL_CYCLES` | Output, RO | 400 MHz cycles during which the current timer-wheel slot was occupied and could not be released. |
| 83 | `0x298` | `WPPP_ATC_DECODED_FIFO_FULL_EPISODES` | Output, RO | Transitions into the decoded-FIFO-full condition. |
| 84 | `0x2a0` | `WPPP_ATC_TIMER_FULL_EPISODES` | Output, RO | Transitions into the timer-slot-full condition. |
| 85 | `0x2a8` | `WPPP_ATC_MSHR_OCCUPANCY` | Output, RO | Packed current MSHR occupancy and lifetime high-water mark. See [status fields](#status-fields). |
| 86 | `0x2b0` | `WPPP_HINT_LINE_DROP_COUNT` | Output, RO | Matching AWVALID cycles while the snoop is occupied, including stalled cycles. Use CSR 97 for accepted packet drops. |
| 87 | `0x2b8` | `WPPP_ENGINE0_FIFO_DROP_COUNT` | Output, RO | Translated fragments rejected at WPPP engine 0's ingress FIFO. Under the ready/valid integration this should remain zero. |
| 88 | `0x2c0` | `WPPP_ENGINE1_FIFO_DROP_COUNT` | Output, RO | Translated fragments rejected at WPPP engine 1's ingress FIFO. Under the ready/valid integration this should remain zero. |
| 89 | `0x2c8` | `WPPP_HINT_LINE_FULL_CYCLES` | Output, RO | 400 MHz cycles for which the one-line hint snoop buffer was occupied. |
| 90 | `0x2d0` | `WPPP_ENGINE0_FIFO_FULL_CYCLES` | Output, RO | 400 MHz cycles for which engine 0's ingress FIFO reported full. |
| 91 | `0x2d8` | `WPPP_ENGINE1_FIFO_FULL_CYCLES` | Output, RO | 400 MHz cycles for which engine 1's ingress FIFO reported full. |
| 92 | `0x2e0` | `WPPP_HINT_LINE_FULL_EPISODES` | Output, RO | Captured packets that entered the one-line snoop buffer. |
| 93 | `0x2e8` | `WPPP_ENGINE0_FIFO_FULL_EPISODES` | Output, RO | Transitions into engine 0 FIFO full. |
| 94 | `0x2f0` | `WPPP_ENGINE1_FIFO_FULL_EPISODES` | Output, RO | Transitions into engine 1 FIFO full. |
| 95 | `0x2f8` | `WPPP_DIAGNOSTICS` | Output, RO | Image configuration, sampled shared read credits in use, and sticky faults. |
| 96 | `0x300` | `WPPP_HINT_ACCEPTED` | Output, RO | Hint-page packets transferred on both AW and W, including busy drops. |
| 97 | `0x308` | `WPPP_HINT_BUSY_DROPS` | Output, RO | Accepted hint packets discarded while the unpacker was occupied. |
| 98 | `0x310` | `PORT0_W_TRANSFERS` | Output, RO | Port 0 physical W handshakes. |
| 99 | `0x318` | `PORT0_W_STALL_CYCLES` | Output, RO | Port 0 WVALID with WREADY low. |
| 100 | `0x320` | `PORT0_W_UNUSED_READY` | Output, RO | Port 0 WREADY with no physical WVALID while WPPP offers data. |
| 101 | `0x328` | `PORT1_W_TRANSFERS` | Output, RO | Port 1 physical W handshakes. |
| 102 | `0x330` | `PORT1_W_STALL_CYCLES` | Output, RO | Port 1 WVALID with WREADY low. |
| 103 | `0x338` | `PORT1_W_UNUSED_READY` | Output, RO | Port 1 WREADY with no physical WVALID while WPPP offers data. |
| 104 | `0x340` | `WPPP_HINT_UNPAIRED_AW` | Output, RO | Accepted hint-page AW without a same-cycle W transfer. Expected zero. |
| 105 | `0x348` | `WPPP_FEATURE_MODE` | RW bit 0 | Read-only signature `0x46494431` (FID1) in bits 63–32. Bit 0 selects 16 feature IDs when set. Reset selects eight VA/count records. Bits 31–1 read zero. |
| 106 | `0x350` | `WPPP_FEATURE_BASE` | RW | Unsigned, nonzero, cacheline-aligned 48-bit **virtual** address of embedding row zero. Upper bits must be zero. |
| 107 | `0x358` | `WPPP_FEATURE_ROW` | RW | Bits 63–32 hold the largest valid ID inclusive. Bits 31–0 hold both row stride and push length in 64-byte lines, any integer from 1 through 16. Both fields reset to zero. |

</details>
