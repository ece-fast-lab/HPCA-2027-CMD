`timescale 1ns/1ps
module mux_cxl_write_tb;
    logic clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    axi_ports wp(), hp(), ctl(), hp_bus(), mem();
    axi_arbiter #(.ARB_BIT_POS(10)) hppb_merge(
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n),
        .axi_r_ch(hp_bus.ar_req), .axi_w_ch(hp_bus.aw_req),
        .p0_axi_r_ch(ctl.ar_resp), .p0_axi_w_ch(ctl.aw_resp),
        .p1_axi_r_ch(hp.ar_resp), .p1_axi_w_ch(hp.aw_resp));
    cxl_axi_arbiter dut(.axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n),
        .axi_r_ch(mem.ar_req), .axi_w_ch(mem.aw_req),
        .p0_axi_r_ch(wp.ar_resp), .p0_axi_w_ch(wp.aw_resp),
        .p1_axi_r_ch(hp_bus.ar_resp), .p1_axi_w_ch(hp_bus.aw_resp));

    task automatic check(logic condition, string reason);
        if (condition !== 1'b1) $fatal(1, "%s", reason);
    endtask

    task automatic prepare(virtual axi_ports leaf, logic [11:0] id, bit w_active);
        leaf.awaddr = 64'h10000 + 64 * id;
        leaf.awid = id;
        leaf.awuser = id[5:0];
        leaf.wdata = {32{4'ha, id}};
        leaf.wstrb = 64'hffff << id[2:0];
        leaf.wlast = 1;
        leaf.awvalid = 1;
        leaf.wvalid = w_active;
    endtask

    task automatic check_address(virtual axi_ports leaf, logic [11:0] tagged_id);
        check(mem.awvalid && mem.awid === tagged_id && mem.awaddr === leaf.awaddr &&
              mem.awuser === leaf.awuser, "address owner, payload or tag changed");
    endtask

    task automatic check_data(virtual axi_ports leaf);
        check(mem.wvalid && mem.wlast && mem.wdata === leaf.wdata &&
              mem.wstrb === leaf.wstrb, "write data ownership or payload changed");
    endtask

    initial begin
        ctl.awvalid = 0; ctl.wvalid = 0; ctl.arvalid = 0;
        wp.awvalid = 0; wp.wvalid = 0; hp.awvalid = 0; hp.wvalid = 0;
        mem.awready = 0; mem.wready = 0;
        repeat (3) @(negedge clk);
        rst_n = 1;
        // WPPP offers both channels. HPPB waits for its local AW handshake.
        prepare(wp, 12'h057, 1);
        prepare(hp, 12'h024, 0);
        @(posedge clk);
        check(wp.awready && !hp.awready, "initial priority");
        @(negedge clk);
        wp.awvalid = 0;
        repeat (4) begin
            @(posedge clk);
            check_address(wp, 12'h057);
            check_data(wp);
            check(!hp.awready, "second owner overtook first");
        end
        @(negedge clk);
        mem.wready = 1;
        @(posedge clk);
        check(wp.wready && !hp.wready, "WPPP W handshake");
        check_data(wp);
        @(negedge clk);
        wp.wvalid = 0;
        mem.wready = 0;
        repeat (4) begin
            @(posedge clk);
            check_address(wp, 12'h057);
            check(!mem.wvalid && !hp.awready, "duplicated W or lost address reservation");
        end
        @(negedge clk);
        mem.awready = 1;
        @(posedge clk);
        check_address(wp, 12'h057);
        @(posedge clk);
        check(hp.awready && !mem.awvalid, "missing HPPB grant");
        @(negedge clk);
        hp.awvalid = 0;
        hp.wvalid = 1;
        @(posedge clk);
        check_address(hp, 12'hc24);
        check_data(hp);
        @(negedge clk);
        mem.awready = 0;
        repeat (4) begin
            @(posedge clk);
            check(!mem.awvalid, "duplicated HPPB AW");
            check_data(hp);
        end
        @(negedge clk);
        mem.wready = 1;
        @(posedge clk);
        check(!wp.wready && hp.wready, "HPPB W handshake");
        check_data(hp);
        @(negedge clk);
        hp.wvalid = 0;
        // Reset with W already sent and AW still stalled. A new HPPB request
        // must get exactly its own address and data on the first post-reset pair.
        prepare(wp, 12'h005, 1);
        @(posedge clk);
        check(wp.awready, "missing pre-reset local AW");
        @(negedge clk);
        wp.awvalid = 0;
        @(posedge clk);
        check_address(wp, 12'h005);
        check_data(wp);
        check(wp.wready, "missing pre-reset W");
        @(negedge clk);
        wp.wvalid = 0;
        rst_n = 0;
        @(negedge clk);
        rst_n = 1;
        mem.awready = 1;
        prepare(hp, 12'h011, 0);
        @(posedge clk);
        check(!mem.awvalid && !mem.wvalid && hp.awready, "stale transfer after reset");
        @(negedge clk);
        hp.awvalid = 0; hp.wvalid = 1;
        @(posedge clk);
        check_address(hp, 12'hc11);
        check_data(hp);
        check(hp.wready, "missing post-reset W");
        @(negedge clk);
        hp.wvalid = 0;
        @(posedge clk);
        check(!mem.awvalid && !mem.wvalid, "duplicate post-reset write");
        $display("WPPP_TEST_PASS: RUN_MUX_CXL_WRITE_PAIR");
        $finish;
    end
    initial begin #5000; $fatal(1, "CXL write-pair timeout"); end
endmodule
