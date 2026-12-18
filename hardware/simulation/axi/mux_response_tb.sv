`timescale 1ns/1ps
module mux_response_tb;
    logic clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    axi_ports hp(), wp(), ctl(), mem();
    mux_tree tree(clk,rst_n,wp,hp,ctl,mem);
    localparam logic [11:0] LOCAL_ID = 'h035;
    string testname;
    bit r_stall, b_stall;
    virtual axi_ports leaves[3]; // WPPP, HPPB control, HPPB data
    localparam logic [11:0] TAG[3] = '{12'h000,12'h800,12'hc00};

    task automatic check(input logic condition, string why);
        if (condition !== 1'b1) $fatal(1,"%s: %s",testname,why);
    endtask

    task automatic init_leaf(virtual axi_ports leaf);
        leaf.arvalid=0; leaf.awvalid=0; leaf.wvalid=0;
        leaf.rready=1; leaf.bready=1;
        leaf.arid=LOCAL_ID; leaf.awid=LOCAL_ID;
        leaf.aruser=3; leaf.awuser=5; leaf.wlast=1; leaf.wstrb='1;
    endtask

    // Create three genuine outstanding reads and writes with colliding local
    // IDs. Complete address and data handshakes before fabricating any response.
    task automatic issue(virtual axi_ports leaf, logic [11:0] wire_id);
        logic got_ar, got_aw;
        got_ar=0; got_aw=0;
        leaf.arid={2'b00,wire_id[9:0]}; leaf.awid=leaf.arid;
        leaf.araddr=64'h10000+64*wire_id;
        leaf.awaddr=64'h20000+64*wire_id;
        leaf.arvalid=1; leaf.awvalid=1;
        while (!got_ar || !got_aw) begin
            @(posedge clk);
            if (mem.arvalid && mem.arready) begin
                check(leaf.arready && !got_ar && mem.arid===wire_id && mem.araddr===leaf.araddr,"AR tag");
                got_ar=1;
            end
            if (mem.awvalid && mem.awready) begin
                check(leaf.awready && !got_aw && mem.awid===wire_id && mem.awaddr===leaf.awaddr,"AW tag");
                got_aw=1;
            end
            @(negedge clk);
            if (got_ar) leaf.arvalid=0;
            if (got_aw) leaf.awvalid=0;
        end
        leaf.wvalid=1; leaf.wdata={32{4'h5,wire_id}};
        @(posedge clk);
        check(leaf.wready && mem.wvalid && mem.wdata===leaf.wdata && mem.wlast, "W owner");
        @(negedge clk);
        leaf.wvalid=0;
    endtask

    task automatic respond(virtual axi_ports leaf, logic [11:0] wire_id, logic [2:0] owners,
                           bit block_r, bit block_b);
        int mem_r, mem_b, leaf_r, leaf_b;
        mem_r=0; mem_b=0; leaf_r=0; leaf_b=0;
        leaf.rready=!block_r; leaf.bready=!block_b;
        mem.rid=wire_id; mem.bid=wire_id; mem.rdata={32{4'ha,wire_id}};
        mem.ruser=1; mem.buser='ha; mem.rresp=2; mem.bresp=3; mem.rlast=1;
        mem.rvalid=1; mem.bvalid=1;
        for (int i=0; i<10; i++) begin
            @(posedge clk);
            if (mem.rvalid && mem.rready) mem_r++;
            if (mem.bvalid && mem.bready) mem_b++;
            if (wp.rvalid || ctl.rvalid || hp.rvalid) begin
                check({wp.rvalid,ctl.rvalid,hp.rvalid}===owners && leaf.rid===LOCAL_ID &&
                      leaf.rdata===mem.rdata && leaf.rlast && leaf.ruser && leaf.rresp===2,"R routing/payload");
                if (leaf.rready) leaf_r++;
            end
            if (wp.bvalid || ctl.bvalid || hp.bvalid) begin
                check({wp.bvalid,ctl.bvalid,hp.bvalid}===owners && leaf.bid===LOCAL_ID &&
                      leaf.buser===4'ha && leaf.bresp===3,"B routing/payload");
                if (leaf.bready) leaf_b++;
            end
            @(negedge clk);
            if (mem_r) mem.rvalid=0;
            if (mem_b) mem.bvalid=0;
            if (i==2) begin leaf.rready=1; leaf.bready=1; end
        end
        check(mem_r==1 && mem_b==1 && leaf_r==1 && leaf_b==1,
              "each response must handshake exactly once at both ends");
    endtask

    // Both levels present HPPB data before the two higher-priority clients
    // arrive. Release AR first, then AW, then stall each accepted owner's W.
    task automatic nested_addresses;
        int owner;
        int order[3] = '{2,0,1};
        mem.arready=0; mem.awready=0; mem.wready=0;
        foreach (leaves[i]) begin
            leaves[i].araddr=64'h1000 + 64*i; leaves[i].awaddr=64'h2000 + 64*i;
            leaves[i].aruser=i+3; leaves[i].awuser=i+7;
            leaves[i].arvalid=(i==2); leaves[i].awvalid=(i==2);
            leaves[i].wvalid=1; leaves[i].wdata={16{32'hacab0000+i}};
            leaves[i].wstrb=64'h101 << i;
        end
        for (int t=0; t<23; t++) begin
            if (t==3) begin ctl.arvalid=1; ctl.awvalid=1; end
            if (t==9) begin wp.arvalid=1; wp.awvalid=1; end
            @(posedge clk);
            check(mem.arvalid && mem.arid=='hc35 && mem.araddr==hp.araddr && mem.aruser==hp.aruser &&
                  mem.awvalid && mem.awid=='hc35 && mem.awaddr==hp.awaddr && mem.awuser==hp.awuser,
                  "nested grant changed during stall");
            @(negedge clk);
        end
        mem.arready=1;
        foreach (order[n]) begin
            owner=order[n];
            @(posedge clk);
            check(mem.arvalid && mem.arid==(TAG[owner]|LOCAL_ID) && mem.araddr==leaves[owner].araddr &&
                  mem.aruser==leaves[owner].aruser && mem.awvalid && mem.awid=='hc35, "AR/AW independence");
            foreach (leaves[i]) check((leaves[i].arvalid && leaves[i].arready)==(i==owner), "wrong AR grant");
            @(negedge clk);
            leaves[owner].arvalid=0;
        end
        mem.awready=1;
        foreach (order[n]) begin
            owner=order[n];
            @(posedge clk);
            check(mem.awvalid && mem.awid==(TAG[owner]|LOCAL_ID) && mem.awaddr==leaves[owner].awaddr &&
                  mem.awuser==leaves[owner].awuser, "wrong nested AW owner or payload");
            foreach (leaves[i]) check((leaves[i].awvalid && leaves[i].awready)==(i==owner), "wrong AW grant");
            @(negedge clk);
            leaves[owner].awvalid=0;
            for (int t=0; t<12; t++) begin
                mem.wready=(t==11);
                @(posedge clk);
                check(!mem.awvalid && mem.wvalid && mem.wlast && mem.wdata===leaves[owner].wdata &&
                      mem.wstrb===leaves[owner].wstrb, "stalled W changed owner or payload");
                foreach (leaves[i]) check((leaves[i].wvalid && leaves[i].wready)==(i==owner && mem.wready), "wrong W grant");
                @(negedge clk);
            end
            leaves[owner].wvalid=0;
            mem.wready=0;
        end
        respond(ctl,'h835,3'b010,0,0);
        respond(hp,'hc35,3'b001,0,0);
        respond(wp,'h035,3'b100,0,0);
    endtask

    task automatic reset_grants;
        for (int pending_w=0; pending_w<2; pending_w++) begin
            hp.arvalid=1; hp.awvalid=1; hp.wvalid=1;
            mem.arready=0; mem.awready=0; mem.wready=0;
            repeat (3) @(negedge clk);
            check(mem.arvalid && mem.arid=='hc35 && mem.awvalid && mem.awid=='hc35, "missing stalled grants");
            if (pending_w) begin
                mem.awready=1;
                @(posedge clk);
                check(hp.awready && mem.awvalid, "failed to establish W ownership before reset");
                @(negedge clk);
                hp.awvalid=0;
                @(posedge clk);
                check(mem.wvalid && !mem.wready, "missing stalled W at reset");
                @(negedge clk);
            end
            rst_n=0;
            hp.arvalid=0; hp.awvalid=0; hp.wvalid=0;
            @(negedge clk);
            rst_n=1; mem.arready=1; mem.awready=1; mem.wready=1;
            issue(wp,'h035);
            respond(wp,'h035,3'b100,0,0);
        end
    endtask

    // R and B carry independent IDs. Rotate which requester is blocked, then
    // accept back-to-back responses while all unselected leaves change READY.
    task automatic split_returns;
        int nr, nb, ro, bo;
        logic [11:0] local_id, rid, bid;
        for (int round=0; round<3; round++) begin
            local_id = (round==0) ? 12'h000 : (round==1) ? 12'h035 : 12'h3ff;
            foreach (leaves[i]) issue(leaves[i],TAG[i]|local_id);
            nr=0; nb=0;
            for (int t=0; t<32; t++) begin
                ro=(round+nr)%3; bo=(round+nb+1)%3;
                foreach (leaves[i]) begin
                    leaves[i].rready=(i==ro) ? t>=15 : !t[0];
                    leaves[i].bready=(i==bo) ? (nb==0 || t>=24) : t[0];
                end
                rid=TAG[ro]|local_id; bid=TAG[bo]|local_id;
                mem.rvalid=nr<3; mem.bvalid=nb<3;
                mem.rid=rid; mem.bid=bid; mem.rdata={32{4'ha,rid}};
                mem.rresp=2; mem.ruser=1; mem.rlast=1; mem.bresp=3; mem.buser=4'h5;
                @(posedge clk);
                foreach (leaves[i]) begin
                    check(leaves[i].rvalid===(nr<3 && ro==i), "wrong R leaf");
                    check(leaves[i].bvalid===(nb<3 && bo==i), "wrong B leaf");
                end
                if (mem.rvalid) begin
                    check(mem.rready===leaves[ro].rready && leaves[ro].rid===local_id &&
                          leaves[ro].rdata===mem.rdata && leaves[ro].ruser && leaves[ro].rlast &&
                          leaves[ro].rresp===mem.rresp, "R payload or backpressure");
                    if (mem.rready) nr++;
                end
                if (mem.bvalid) begin
                    check(mem.bready===leaves[bo].bready && leaves[bo].bid===local_id &&
                          leaves[bo].bresp===mem.bresp && leaves[bo].buser===mem.buser, "B payload or backpressure");
                    if (mem.bready) nb++;
                end
                @(negedge clk);
            end
            check(nr==3 && nb==3, "split responses failed to drain");
            mem.rvalid=0; mem.bvalid=0;
        end
    endtask

    initial begin
        if ($test$plusargs("RUN_MUX_RESPONSE_ROUTING")) testname="RUN_MUX_RESPONSE_ROUTING";
        else if ($test$plusargs("RUN_MUX_RESPONSE_R_STALL")) testname="RUN_MUX_RESPONSE_R_STALL";
        else if ($test$plusargs("RUN_MUX_RESPONSE_B_STALL")) testname="RUN_MUX_RESPONSE_B_STALL";
        else if ($test$plusargs("RUN_MUX_REQUEST_NESTED")) testname="RUN_MUX_REQUEST_NESTED";
        else if ($test$plusargs("RUN_MUX_REQUEST_RESET")) testname="RUN_MUX_REQUEST_RESET";
        else if ($test$plusargs("RUN_MUX_RESPONSE_SPLIT")) testname="RUN_MUX_RESPONSE_SPLIT";
        else $fatal(1,"select a mux response case");
        r_stall=testname=="RUN_MUX_RESPONSE_R_STALL";
        b_stall=testname=="RUN_MUX_RESPONSE_B_STALL";
        leaves[0]=wp; leaves[1]=ctl; leaves[2]=hp;
        foreach (leaves[i]) init_leaf(leaves[i]);
        mem.rvalid=0; mem.bvalid=0; mem.awready=1; mem.arready=1; mem.wready=1;
        repeat (5) @(negedge clk);
        rst_n=1;
        case (testname)
            "RUN_MUX_REQUEST_NESTED": nested_addresses();
            "RUN_MUX_REQUEST_RESET": reset_grants();
            "RUN_MUX_RESPONSE_SPLIT": split_returns();
            default: begin
                issue(wp,'h035); issue(ctl,'h835); issue(hp,'hc35);
                respond(hp,'hc35,3'b001,r_stall,b_stall);
                respond(ctl,'h835,3'b010,0,0);
                respond(wp,'h035,3'b100,0,0);
            end
        endcase
        $display("WPPP_TEST_PASS: %s",testname);
        $finish;
    end
    initial begin #5000; $fatal(1,"mux response timeout"); end
endmodule
