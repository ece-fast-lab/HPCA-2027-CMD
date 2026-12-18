// Hold the complete WPPP payload across the 400 -> 125 MHz boundary.
// Sum the per-engine 64-bit counters only in the CSR domain. The two ports
// in each sum, diagnostics and ATC statistics share one sampling edge.
module wppp_csr_snapshot (
    input  logic        src_clk, src_rst_n, dst_clk, dst_rst_n,
    input  logic [63:0] src_stats [0:25],
    input  logic [63:0] abort0, abort1, success0, success1,
    input  logic [9:0]  outstanding0, outstanding1,
    input  logic [1:0]  unmatched, credit_fault,
    input  logic [63:0] hint_accepted, hint_busy_drops, hint_unpaired,
    input  logic [1:0]  write_queued, write_valid, write_ready,
    output logic [63:0] dst_stats [0:35],
    output logic [63:0] abort_sum, success_sum
);
    import wppp_atc_config::*;
    logic [63:0] src [0:39], dst [0:39];
    logic [1:0] unmatched_seen, credit_fault_seen;
    // Faults persist across ATC flushes, until the AXI domain resets.
    always_ff @(posedge src_clk) begin
        if (!src_rst_n) begin
            unmatched_seen <= '0;
            credit_fault_seen <= '0;
        end else begin
            unmatched_seen <= unmatched_seen | unmatched;
            credit_fault_seen <= credit_fault_seen | credit_fault;
        end
    end
    for (genvar i=0; i<26; i++) assign src[i] = src_stats[i];
    assign src[26] = {16'h5750, 8'd1, 8'(COVERAGE_GIB), 4'(BANKS), 4'(WARM_HIT_CYCLES),
                      credit_fault_seen, unmatched_seen, outstanding1, outstanding0};
    assign src[27] = hint_accepted;    // CSR 96
    assign src[28] = hint_busy_drops;  // CSR 97
    // Observe the final shared W interface, one registered event per cycle.
    // Keep the counter enables off the arbitration and FIFO control paths.
    for (genvar p=0; p<2; p++) begin : write_monitor
        logic transfer, stalled, unused_ready;
        logic [63:0] transfers, stall_cycles, unused_cycles;
        always_ff @(posedge src_clk) begin
            if (!src_rst_n) begin
                transfer <= 1'b0;
                stalled <= 1'b0;
                unused_ready <= 1'b0;
                transfers <= '0;
                stall_cycles <= '0;
                unused_cycles <= '0;
            end else begin
                transfer <= write_valid[p] && write_ready[p];
                stalled <= write_valid[p] && !write_ready[p];
                unused_ready <= write_queued[p] && write_ready[p] && !write_valid[p];
                if (transfer) transfers <= transfers + 1'b1;
                if (stalled) stall_cycles <= stall_cycles + 1'b1;
                if (unused_ready) unused_cycles <= unused_cycles + 1'b1;
            end
        end
        assign src[29+3*p] = transfers;      // CSR 98 / 101
        assign src[30+3*p] = stall_cycles;   // CSR 99 / 102
        assign src[31+3*p] = unused_cycles;  // CSR 100 / 103
    end
    assign src[35] = hint_unpaired;          // CSR 104
    assign src[36] = abort0;
    assign src[37] = abort1;
    assign src[38] = success0;
    assign src[39] = success1;

    wppp_stats_cdc #(.STATS_COUNT(40), .SNAPSHOT_LOG2_CYCLES(6)) snapshots (
        .src_clk, .src_rst_n, .src_stats(src), .dst_clk, .dst_rst_n, .dst_stats(dst)
    );
    for (genvar i=0; i<36; i++) assign dst_stats[i] = dst[i];
    assign abort_sum   = dst[36] + dst[37];
    assign success_sum = dst[38] + dst[39];
endmodule
