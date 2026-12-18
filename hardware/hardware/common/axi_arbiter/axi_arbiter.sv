module axi_arbiter
#(
    parameter ARB_BIT_POS = 11,
    parameter bit LIMIT_CXL_READS = 1'b0
)
(
    input logic                       axi4_mm_clk,
    input logic                       axi4_mm_rst_n,

    axi_ports.ar_req                  axi_r_ch,
    axi_ports.aw_req                  axi_w_ch,

    axi_ports.ar_resp                 p0_axi_r_ch,
    axi_ports.aw_resp                 p0_axi_w_ch,

    axi_ports.ar_resp                 p1_axi_r_ch,
    axi_ports.aw_resp                 p1_axi_w_ch,
    output logic [9:0]               read_outstanding,
    output logic                     credit_fault
);

    // Each level replaces its tag bit on requests and removes it on replies.
    // Write
    assign  axi_w_ch.awlen        = '0   ;
    assign  axi_w_ch.awsize       = 3'b110   ; // must tie to 3'b110
    assign  axi_w_ch.awburst      = '0   ;
    assign  axi_w_ch.awprot       = '0   ;
    assign  axi_w_ch.awqos        = '0   ;
    assign  axi_w_ch.awcache      = '0   ;
    assign  axi_w_ch.awlock       = '0   ;
    assign  axi_w_ch.awregion     = '0   ;
    assign  axi_w_ch.awatop       = '0   ;
    assign  axi_w_ch.wuser        = '0   ;

    // Port 0 has priority for a new address. Once port 1 is presented
    // under stall, keep it selected through the accepting edge. Each source
    // already holds its own VALID and payload until its READY handshake.
    logic aw_hold_p1, aw_select_p1;
    logic w_pending, w_owner_p1;
    assign aw_select_p1 = aw_hold_p1 || !p0_axi_w_ch.awvalid;

    always_ff @(posedge axi4_mm_clk) begin
        if (!axi4_mm_rst_n) begin
            aw_hold_p1 <= 1'b0;
            w_pending <= 1'b0;
            w_owner_p1 <= 1'b0;
        end else begin
            aw_hold_p1 <= aw_select_p1 && axi_w_ch.awvalid && !axi_w_ch.awready;
            if (axi_w_ch.awvalid && axi_w_ch.awready) begin
                w_pending <= 1'b1;
                w_owner_p1 <= aw_select_p1;
            end else if (axi_w_ch.wvalid && axi_w_ch.wready) begin
                w_pending <= 1'b0;
            end
        end
    end

    assign axi_w_ch.awid = 12'({aw_select_p1, aw_select_p1 ? p1_axi_w_ch.awid[ARB_BIT_POS-1:0] :
                                                         p0_axi_w_ch.awid[ARB_BIT_POS-1:0]});
    assign axi_w_ch.awaddr = aw_select_p1 ? p1_axi_w_ch.awaddr : p0_axi_w_ch.awaddr;
    assign axi_w_ch.awuser = aw_select_p1 ? p1_axi_w_ch.awuser : p0_axi_w_ch.awuser;
    assign axi_w_ch.awvalid = !w_pending && (aw_select_p1 ? p1_axi_w_ch.awvalid : p0_axi_w_ch.awvalid);
    assign p0_axi_w_ch.awready = !w_pending && !aw_select_p1 && axi_w_ch.awready;
    assign p1_axi_w_ch.awready = !w_pending &&  aw_select_p1 && axi_w_ch.awready;

    // One 64-byte beat per AW. Only the accepted AW owner can transfer W.
    assign axi_w_ch.wvalid = w_pending && (w_owner_p1 ? p1_axi_w_ch.wvalid : p0_axi_w_ch.wvalid);
    assign axi_w_ch.wdata = w_owner_p1 ? p1_axi_w_ch.wdata : p0_axi_w_ch.wdata;
    assign axi_w_ch.wstrb = w_owner_p1 ? p1_axi_w_ch.wstrb : p0_axi_w_ch.wstrb;
    assign axi_w_ch.wlast = w_owner_p1 ? p1_axi_w_ch.wlast : p0_axi_w_ch.wlast;
    assign p0_axi_w_ch.wready = w_pending && !w_owner_p1 && axi_w_ch.wready;
    assign p1_axi_w_ch.wready = w_pending &&  w_owner_p1 && axi_w_ch.wready;

    assign axi_w_ch.bready = axi_w_ch.bid[ARB_BIT_POS] ? p1_axi_w_ch.bready : p0_axi_w_ch.bready;

    always_comb begin
        p0_axi_w_ch.bvalid = axi_w_ch.bvalid & axi_w_ch.bid[ARB_BIT_POS] == 1'b0;
        p1_axi_w_ch.bvalid = axi_w_ch.bvalid & axi_w_ch.bid[ARB_BIT_POS] == 1'b1;

        p0_axi_w_ch.bid = '0;
        p0_axi_w_ch.bid[ARB_BIT_POS-1:0] = axi_w_ch.bid[ARB_BIT_POS-1:0];
        p0_axi_w_ch.bresp = axi_w_ch.bresp;
        p0_axi_w_ch.buser = axi_w_ch.buser;

        p1_axi_w_ch.bid = '0;
        p1_axi_w_ch.bid[ARB_BIT_POS-1:0] = axi_w_ch.bid[ARB_BIT_POS-1:0];
        p1_axi_w_ch.bresp = axi_w_ch.bresp;
        p1_axi_w_ch.buser = axi_w_ch.buser;
    end


// READ
    assign  axi_r_ch.arlen        = '0   ;
    assign  axi_r_ch.arsize       = 3'b110   ; // must tie to 3'b110
    assign  axi_r_ch.arburst      = '0   ;
    assign  axi_r_ch.arprot       = '0   ;
    assign  axi_r_ch.arqos        = '0   ;
    assign  axi_r_ch.arcache      = '0   ;
    assign  axi_r_ch.arlock       = '0   ;
    assign  axi_r_ch.arregion     = '0   ;

    logic ar_hold_p1, ar_select_p1, read_admit;
    // The two final CXL merges each feed one 512-entry response RAM.
    // Every AR is a single beat. Reserve a slot until the selected client
    // takes R, including error responses and periods of write backpressure.
    if (LIMIT_CXL_READS) begin : read_credits
        localparam logic [9:0] READ_LIMIT = 10'd480;
        logic [9:0] outstanding_reads;
        logic full;
        wire issue = axi_r_ch.arvalid && axi_r_ch.arready;
        wire retire = axi_r_ch.rvalid && axi_r_ch.rready;

        // Observation only. No debug logic on the admission path.
        assign read_outstanding = outstanding_reads;
        assign credit_fault = (outstanding_reads > READ_LIMIT) ||
                              (retire && !issue && outstanding_reads == 0);

        // Register the full flag so the counter comparison stays off the AR
        // handshake path. At full, an R handshake reopens AR the next cycle.
        assign read_admit = axi4_mm_rst_n && !full;
        always_ff @(posedge axi4_mm_clk) begin
            if (!axi4_mm_rst_n) begin
                outstanding_reads <= '0;
                full <= 1'b0;
            end else begin
                case ({issue, retire})
                    2'b10: begin
                        outstanding_reads <= outstanding_reads + 1'b1;
                        full <= outstanding_reads == READ_LIMIT - 1'b1;
                    end
                    2'b01: begin
                        if (outstanding_reads != '0)
                            outstanding_reads <= outstanding_reads - 1'b1;
                        full <= 1'b0;
                    end
                    default: ; // Simultaneous handshakes leave the reservation count unchanged.
                endcase
            end
        end
    end else begin : unbounded_inner_merge
        assign read_admit = 1'b1;
        assign read_outstanding = '0;
        assign credit_fault = 1'b0;
    end
    assign ar_select_p1 = ar_hold_p1 || !p0_axi_r_ch.arvalid;

    always_ff @(posedge axi4_mm_clk) begin
        if (!axi4_mm_rst_n)
            ar_hold_p1 <= 1'b0;
        else
            ar_hold_p1 <= ar_select_p1 && axi_r_ch.arvalid && !axi_r_ch.arready;
    end

    assign axi_r_ch.arid = 12'({ar_select_p1, ar_select_p1 ? p1_axi_r_ch.arid[ARB_BIT_POS-1:0] :
                                                         p0_axi_r_ch.arid[ARB_BIT_POS-1:0]});
    assign axi_r_ch.araddr = ar_select_p1 ? p1_axi_r_ch.araddr : p0_axi_r_ch.araddr;
    assign axi_r_ch.aruser = ar_select_p1 ? p1_axi_r_ch.aruser : p0_axi_r_ch.aruser;
    assign axi_r_ch.arvalid = read_admit && (ar_select_p1 ? p1_axi_r_ch.arvalid : p0_axi_r_ch.arvalid);
    // Port 0 can see idle READY, as before, except while a port 1 offer is locked.
    assign p0_axi_r_ch.arready = read_admit && !ar_hold_p1 && axi_r_ch.arready;
    assign p1_axi_r_ch.arready = read_admit && ar_select_p1 && axi_r_ch.arready;

    assign axi_r_ch.rready = axi_r_ch.rid[ARB_BIT_POS] ? p1_axi_r_ch.rready : p0_axi_r_ch.rready;

    always_comb begin
        p0_axi_r_ch.rvalid = axi_r_ch.rvalid & axi_r_ch.rid[ARB_BIT_POS] == 1'b0;
        p1_axi_r_ch.rvalid = axi_r_ch.rvalid & axi_r_ch.rid[ARB_BIT_POS] == 1'b1;

        p0_axi_r_ch.rid = '0;
        p0_axi_r_ch.rid[ARB_BIT_POS-1:0] = axi_r_ch.rid[ARB_BIT_POS-1:0];
        p0_axi_r_ch.rresp = axi_r_ch.rresp;
        p0_axi_r_ch.ruser = axi_r_ch.ruser;
        p0_axi_r_ch.rlast = axi_r_ch.rlast;
        p0_axi_r_ch.rdata = axi_r_ch.rdata;

        p1_axi_r_ch.rid = '0;
        p1_axi_r_ch.rid[ARB_BIT_POS-1:0] = axi_r_ch.rid[ARB_BIT_POS-1:0];
        p1_axi_r_ch.rresp = axi_r_ch.rresp;
        p1_axi_r_ch.ruser = axi_r_ch.ruser;
        p1_axi_r_ch.rlast = axi_r_ch.rlast;
        p1_axi_r_ch.rdata = axi_r_ch.rdata;
    end

endmodule

// The internal arbiters select the W owner on an accepted AW. At the CXL
// boundary, accept that address locally so even an AW-first client can
// offer W while the endpoint is waiting to see WVALID before raising AWREADY.
module cxl_axi_arbiter (
    input logic axi4_mm_clk,
    input logic axi4_mm_rst_n,
    axi_ports.ar_req axi_r_ch,
    axi_ports.aw_req axi_w_ch,
    axi_ports.ar_resp p0_axi_r_ch,
    axi_ports.aw_resp p0_axi_w_ch,
    axi_ports.ar_resp p1_axi_r_ch,
    axi_ports.aw_resp p1_axi_w_ch,
    output logic [9:0] read_outstanding,
    output logic credit_fault
);
    axi_ports merged();
    axi_arbiter #(.ARB_BIT_POS(11), .LIMIT_CXL_READS(1'b1)) merge (
        .axi4_mm_clk, .axi4_mm_rst_n, .axi_r_ch, .axi_w_ch(merged.aw_req),
        .p0_axi_r_ch, .p0_axi_w_ch, .p1_axi_r_ch, .p1_axi_w_ch,
        .read_outstanding, .credit_fault
    );

    logic aw_pending, w_pending;
    logic [11:0] held_id;
    logic [63:0] held_address;
    logic [5:0] held_user;
    assign merged.awready = axi4_mm_rst_n && !aw_pending && !w_pending;

    always_ff @(posedge axi4_mm_clk) begin
        if (!axi4_mm_rst_n) begin
            aw_pending <= 1'b0;
            w_pending <= 1'b0;
        end else if (merged.awvalid && merged.awready) begin
            held_id <= merged.awid;
            held_address <= merged.awaddr;
            held_user <= merged.awuser;
            aw_pending <= 1'b1;
            w_pending <= 1'b1;
        end else begin
            if (axi_w_ch.awvalid && axi_w_ch.awready) aw_pending <= 1'b0;
            if (axi_w_ch.wvalid && axi_w_ch.wready) w_pending <= 1'b0;
        end
    end

    assign axi_w_ch.awvalid = axi4_mm_rst_n && aw_pending;
    assign axi_w_ch.awid = held_id;
    assign axi_w_ch.awaddr = held_address;
    assign axi_w_ch.awuser = held_user;
    // These attributes are constants at the output of the inner arbiter.
    assign axi_w_ch.awlen = merged.awlen;
    assign axi_w_ch.awsize = merged.awsize;
    assign axi_w_ch.awburst = merged.awburst;
    assign axi_w_ch.awprot = merged.awprot;
    assign axi_w_ch.awqos = merged.awqos;
    assign axi_w_ch.awcache = merged.awcache;
    assign axi_w_ch.awlock = merged.awlock;
    assign axi_w_ch.awregion = merged.awregion;
    assign axi_w_ch.awatop = merged.awatop;
    assign axi_w_ch.wvalid = axi4_mm_rst_n && w_pending && merged.wvalid;
    assign merged.wready = axi4_mm_rst_n && w_pending && axi_w_ch.wready;
    assign axi_w_ch.wdata = merged.wdata;
    assign axi_w_ch.wstrb = merged.wstrb;
    assign axi_w_ch.wlast = merged.wlast;
    assign axi_w_ch.wuser = merged.wuser;
    assign merged.bvalid = axi_w_ch.bvalid;
    assign merged.bid = axi_w_ch.bid;
    assign merged.bresp = axi_w_ch.bresp;
    assign merged.buser = axi_w_ch.buser;
    assign axi_w_ch.bready = merged.bready;
endmodule
