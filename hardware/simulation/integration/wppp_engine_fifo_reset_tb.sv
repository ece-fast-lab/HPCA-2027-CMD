`timescale 1ns/1ps

module wppp_engine_fifo_reset_tb;
    localparam logic [63:0] BASE = 64'h82_0000_0000;
    bit clk, rst_n, hint_valid;
    logic [63:0] hint_address;
    logic hint_ready;
    logic [63:0] abort_count, ok_count;
    axi_ports bus();

    always #1.25 clk = !clk;

    wppprefetch_rw_pipeline_v2 dut (
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n),
        .wppp_axi_r_ch(bus.ar_req), .wppp_axi_w_ch(bus.aw_req),
        .csr_aruser('0), .csr_awuser('0), .start_address_i(BASE),
        .enable_prefetch_i(1'b1), .address_lower_i('0), .address_upper_i(34'h200000000),
        .enqueue_valid_i(hint_valid), .enqueue_address_i(hint_address), .enqueue_num_of_cl_i(16'd1),
        .clst_d1_tvalid(1'b0), .clst_d1_tdata('0), .csr_flush_lut(1'b0),
        .addr_seen(1'b0), .abort_op(1'b0), .frvalid(1'b1), .frdata(1'b1),
        .hint_fifo_ready(hint_ready), .prefetch_abt_cnt(abort_count), .prefetch_ok_cnt(ok_count)
    );

    wppp_csr_probe probe (.clk,.rst_n,.unmatched(dut.unmatched_return),.ok_count,.abort_count);

    int cycle, reads, returns, write_addresses, write_beats;
    int hint_cycle, read_cycle, return_cycle, aw_cycle, w_cycle;
    logic [11:0] last_id;
    logic [63:0] read_address, write_address;
    logic [511:0] write_data;

    always @(posedge clk) begin
        cycle++;
        if (!rst_n) begin
            reads = 0;
            returns = 0;
            write_addresses = 0;
            write_beats = 0;
        end else begin
            if (hint_valid && hint_ready) hint_cycle = cycle;
            if (bus.arvalid && bus.arready) begin
                reads++;
                read_cycle = cycle;
                last_id = bus.arid;
                read_address = bus.araddr;
            end
            if (bus.rvalid && bus.rready) begin
                returns++;
                return_cycle = cycle;
            end
            if (bus.awvalid && bus.awready) begin
                write_addresses++;
                aw_cycle = cycle;
                write_address = bus.awaddr;
            end
            if (bus.wvalid && bus.wready) begin
                write_beats++;
                w_cycle = cycle;
                write_data = bus.wdata;
            end
        end
    end

    task automatic send_hint(input logic [63:0] address);
        if (hint_ready !== 1'b1) $fatal(1, "Engine rejected test hint");
        hint_address = address;
        hint_valid = 1;
        @(negedge clk);
        hint_valid = 0;
        repeat (12) @(negedge clk);
    endtask

    task automatic return_line(input logic [63:0] address);
        if (bus.rready !== 1'b1) $fatal(1, "Response FIFO stalled at %h", address);
        bus.rid = last_id;
        bus.rdata = {8{address}};
        bus.rvalid = 1;
        @(negedge clk);
        bus.rvalid = 0;
        repeat (12) @(negedge clk);
    endtask

    task automatic reset_engine();
        rst_n = 0;
        repeat (3) @(negedge clk);
        if (hint_ready !== 1'b0 || bus.rready !== 1'b0)
            $fatal(1, "FIFO accepted work during reset");
        bus.arready = 1;
        bus.awready = 1;
        bus.wready = 1;
        rst_n = 1;
        @(negedge clk);
        if (hint_ready !== 1'b1 || bus.rready !== 1'b1 || dut.hb_req_inst.queue_empty !== 1'b1)
            $fatal(1, "FIFO failed to become ready on the first clock after reset");
        repeat (20) @(negedge clk);
        if (reads != 0 || write_addresses != 0 || write_beats != 0)
            $fatal(1, "Pre-reset AXI work escaped AR/AW/W=%0d/%0d/%0d", reads, write_addresses, write_beats);
    endtask

    task automatic exercise_reset(input bit data_first, input logic [63:0] base);
        logic [63:0] fresh;
        fresh = base + 'h400;
        // Leave one push partially accepted, an AR stalled, and a second hint queued.
        bus.awready = !data_first;
        bus.wready = data_first;
        send_hint(base);
        if (read_address !== base) $fatal(1, "Wrong initial AR");
        return_line(base);
        if (bus.awvalid !== data_first || bus.wvalid !== !data_first)
            $fatal(1, "Expected only the unaccepted push channel to remain valid");
        bus.arready = 0;
        send_hint(base + 'h100);
        send_hint(base + 'h200);
        if (bus.arvalid !== 1'b1 || bus.araddr !== base + 'h100 || dut.hb_req_inst.usedw !== 8'd1)
            $fatal(1, "Failed to queue both a pending and an unread hint");

        reset_engine();
        send_hint(fresh);
        if (reads != 1 || read_address !== fresh || read_cycle - hint_cycle != 3)
            $fatal(1, "Fresh hint failed AR count, address or three-cycle latency");
        return_line(fresh);
        if (returns != 1 || write_addresses != 1 || write_beats != 1 ||
            write_address !== fresh || write_data !== {8{fresh}} ||
            aw_cycle - return_cycle != 5 || w_cycle - return_cycle != 5 ||
            ok_count !== 64'd1 || abort_count !== 64'd0)
            $fatal(1, "Fresh push failed count, payload or five-cycle latency");
        $display("FIFO_RESET data_first=%b fresh=%h hint_to_AR=%0d R_to_AW=%0d R_to_W=%0d",
                 data_first, fresh, read_cycle - hint_cycle, aw_cycle - return_cycle, w_cycle - return_cycle);
    endtask

    // Prime near the rollover boundary only in this test. Every increment
    // after release comes from an actual AXI transfer or rejected fragment.
    task automatic csr64;
        repeat(8) @(negedge clk);
        reset_engine();
        @(negedge clk);
        force dut.genblk1.ncp_inst.success_cnt_r = 64'hffff_ffff;
        force dut.abort_count = 64'hffff_ffff;
        #0.1;
        release dut.genblk1.ncp_inst.success_cnt_r;
        release dut.abort_count;
        probe.ok1=64'h2_0000_0004;
        probe.abort1=64'h4_0000_0007;
        probe.settle();
        probe.check_read(62,64'h5_0000_0006);
        probe.check_read(63,64'h3_0000_0003);
        probe.check_read(95,probe.IMAGE);
        @(negedge clk);
        send_hint(BASE);
        return_line(BASE);
        send_hint(BASE-64);
        send_hint(BASE+64);
        bus.rresp=2'b10;
        return_line(BASE+64);
        bus.rresp='0;
        if (ok_count!==64'h1_0000_0000 || abort_count!==64'h1_0000_0001 ||
            reads!=2 || write_beats!=1) $fatal(1,"engine rollover miscount ok=%h abort=%h reads=%0d writes=%0d",ok_count,abort_count,reads,write_beats);
        probe.outstanding0=10'd480;
        probe.outstanding1=10'd359;
        probe.settle();
        probe.check_read(62,64'h5_0000_0008);
        probe.check_read(63,64'h3_0000_0004);
        probe.check_read(63,64'h3_0000_0000,8'hf0);
        probe.check_read(95,probe.IMAGE | (64'd359<<10) | 64'd480);
        for (int i=0;i<26;i++) probe.check_read(69+i,64'h80000000deadbe00+i);
        // A duplicate response is unmatched, and the other port reports
        // a one-cycle credit fault. Both must survive the CDC.
        @(negedge clk);
        probe.faults=2'b10;
        @(negedge clk); probe.faults=0;
        return_line(BASE+64);
        probe.outstanding0=0;
        probe.outstanding1=0;
        probe.settle();
        probe.check_write_ignored(95,probe.IMAGE | 64'h0090_0000);
        probe.check_write_ignored(63,64'h3_0000_0004);
        probe.write_activity();
        probe.pfn_wrap();
        rst_n=0;
        probe.ok1=0; probe.abort1=0;
        repeat(15) @(negedge clk);
        reset_engine();
        probe.settle();
        probe.check_read(62,0);
        probe.check_read(63,0);
        probe.check_read(7,0);
        probe.check_read(95,probe.IMAGE);
        for (int i=96;i<=104;i++) probe.check_read(i,0);
        $display("WPPP_TEST_PASS: RUN_INT_CSR64");
    endtask
    initial begin
        #250000; $fatal(1,"CSR or reset test timed out");
    end

    initial begin
        bus.rvalid = 0;
        bus.rid = '0;
        bus.rlast = 1;
        bus.rresp = '0;
        bus.ruser = '0;
        bus.rdata = '0;
        bus.bvalid = 0;
        bus.bid = '0;
        bus.bresp = '0;
        bus.buser = '0;
        if ($test$plusargs("RUN_INT_CSR64")) begin
            csr64();
            $finish;
        end
        reset_engine();
        exercise_reset(1'b1, BASE + 'h20000);
        reset_engine();
        exercise_reset(1'b0, BASE + 'h50000);
        $display("WPPP_TEST_PASS: RUN_INT_ENGINE_FIFO_RESET");
        $finish;
    end
endmodule
