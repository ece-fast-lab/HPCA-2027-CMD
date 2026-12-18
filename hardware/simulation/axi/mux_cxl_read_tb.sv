`timescale 1ns/1ps
module mux_cxl_read_tb;
    logic clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    axi_ports wp(), ctl(), hp(), hp_bus(), mem();
    virtual axi_ports clients[3];
    axi_arbiter #(.ARB_BIT_POS(10)) hp_merge(
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n),
        .axi_r_ch(hp_bus.ar_req), .axi_w_ch(hp_bus.aw_req),
        .p0_axi_r_ch(ctl.ar_resp), .p0_axi_w_ch(ctl.aw_resp),
        .p1_axi_r_ch(hp.ar_resp), .p1_axi_w_ch(hp.aw_resp));
    cxl_axi_arbiter dut(.axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n),
        .axi_r_ch(mem.ar_req), .axi_w_ch(mem.aw_req),
        .p0_axi_r_ch(wp.ar_resp), .p0_axi_w_ch(wp.aw_resp),
        .p1_axi_r_ch(hp_bus.ar_resp), .p1_axi_w_ch(hp_bus.aw_resp));

    localparam logic [11:0] OWNER_TAG[3] = '{12'h000, 12'h800, 12'hc00};
    bit [4095:0] live;
    int issued, returned;

    function automatic logic [11:0] wire_id(int seq);
        return OWNER_TAG[seq % 3] | 12'(seq / 3);
    endfunction

    task automatic check(logic condition, string msg);
        if (condition !== 1'b1)
            $fatal(1, "%s (issued=%0d returned=%0d)", msg, issued, returned);
    endtask

    // Observe both sides of the merge. A local handshake must correspond to
    // exactly one external handshake, including when two clients are offering.
    always @(posedge clk) begin
        int ar_clients, r_clients;
        if (!rst_n) begin
            live = '0;
            issued = 0;
            returned = 0;
        end else begin
            ar_clients = 0;
            r_clients = 0;
            foreach (clients[c]) begin
                if (clients[c].arvalid && clients[c].arready) begin
                    ar_clients++;
                    check(mem.arid == (OWNER_TAG[c] | clients[c].arid) &&
                          mem.araddr == clients[c].araddr && mem.aruser == clients[c].aruser,
                          "issued AR owner or payload");
                end
                if (clients[c].rvalid && clients[c].rready) begin
                    r_clients++;
                    check(mem.rid == (OWNER_TAG[c] | clients[c].rid) &&
                          clients[c].rresp == mem.rresp && clients[c].rlast &&
                          clients[c].rdata == mem.rdata, "returned R owner or payload");
                end
            end
            check(ar_clients == int'(mem.arvalid && mem.arready), "AR handshake disagreement");
            check(r_clients == int'(mem.rvalid && mem.rready), "R handshake disagreement");
            if (r_clients == 1) begin
                check(live[mem.rid], "reply without a reservation");
                live[mem.rid] = 0;
                returned++;
            end
            if (ar_clients == 1) begin
                check(!live[mem.arid], "ID reused while outstanding");
                live[mem.arid] = 1;
                issued++;
            end
            check(issued - returned <= 480, "a 481st read was accepted");
        end
    end

    task automatic offer(int seq);
        clients[seq % 3].arid = 12'(seq / 3);
        clients[seq % 3].araddr = 64'h10000 + 64 * seq;
        clients[seq % 3].aruser = 6'(seq);
        clients[seq % 3].arvalid = 1;
    endtask

    task automatic accept_ar(int seq);
        @(posedge clk);
        check(mem.arvalid && mem.arready && mem.arid == wire_id(seq), "expected read did not issue");
        @(negedge clk);
        clients[seq % 3].arvalid = 0;
    endtask

    task automatic offer_response(int seq, logic [1:0] resp);
        mem.rvalid = 1;
        mem.rid = wire_id(seq);
        mem.rresp = resp;
        mem.rdata = 512'(seq);
    endtask

    task automatic fill_window();
        for (int i = 0; i < 480; i++) begin
            offer(i);
            accept_ar(i);
        end
        check(issued - returned == 480, "available credits were underused");
    endtask

    initial begin
        clients = '{wp, ctl, hp};
        foreach (clients[c]) begin
            clients[c].arvalid = 0;
            clients[c].rready = 1;
            clients[c].awvalid = 0;
            clients[c].wvalid = 0;
            clients[c].bready = 1;
        end
        mem.arready = 1; mem.rvalid = 0; mem.rid = 0; mem.rlast = 1; mem.ruser = 0;
        mem.awready = 1; mem.wready = 1; mem.bvalid = 0;
        repeat (3) @(negedge clk);
        rst_n = 1;
        fill_window();
        offer(481); // address-list client
        hp.rready = 0;
        offer_response(2, 2'b10);
        repeat (16) begin
            @(posedge clk);
            check(!mem.arvalid && !ctl.arready && !mem.rready && hp.rvalid,
                  "full port admitted a read while an error reply was stalled");
            @(negedge clk);
        end
        hp.rready = 1;
        mem.arready = 0;
        @(negedge clk); // HPPB accepts SLVERR and frees one slot.
        mem.rvalid = 0;
        @(negedge clk); // The external port has now sampled the stalled address-list offer.
        offer(480); // WPPP has higher arbitration priority.
        repeat (5) begin
            @(posedge clk);
            check(mem.arvalid && mem.arid == wire_id(481) &&
                  mem.araddr == ctl.araddr && mem.aruser == ctl.aruser, "stalled AR changed owner");
            @(negedge clk);
        end
        mem.arready = 1;
        offer_response(0, 2'b11); // Simultaneous AR + DECERR leaves the count at 479.
        accept_ar(481);
        mem.rvalid = 0;
        accept_ar(480);
        check(issued - returned == 480, "simultaneous issue and retire lost a credit");
        for (int i = 481; i >= 0; i--) begin
            if (live[wire_id(i)]) begin
                offer_response(i, 2'b00);
                @(negedge clk);
            end
        end
        mem.rvalid = 0;
        check(live == '0 && issued == returned, "out-of-order drain");

        fill_window();
        rst_n = 0; // Bridge and clients enter link reset together.
        offer(480);
        repeat (3) begin
            @(posedge clk);
            check(!mem.arvalid && !wp.arready, "read admitted during reset");
            @(negedge clk);
        end
        rst_n = 1;
        accept_ar(480);
        offer_response(480, 2'b00);
        @(negedge clk);
        mem.rvalid = 0;
        check(issued == 1 && returned == 1 && live == '0, "post-reset read did not drain");
        $display("WPPP_TEST_PASS: RUN_MUX_CXL_READ_CREDITS");
        $finish;
    end
    initial begin #50000; $fatal(1, "CXL read credit timeout"); end
endmodule
