`timescale 1ns/1ps
module mux_engines_tb;
    import mig_params::ACTUAL_MIG_GRP_SIZE;
    localparam int SLOTS = ACTUAL_MIG_GRP_SIZE/2;
    localparam logic [63:0] SRC = 'h100000, DST = 'h200000, HINT = 'h300000;
    int hint_lines;
    logic [63:0] src_base = SRC, dst_base = DST;
    logic clk = 0, rst_n = 0, enqueue, new_pair;
    logic [5:0] hp_awuser = 6'h05;
    always #5 clk = ~clk;
    axi_ports hp(), wp(), ctl(), mem();
    mux_tree tree(clk, rst_n, wp, hp, ctl, mem);

    logic [63:0] src[SLOTS], dst[SLOTS], migrations, pushes;
    hot_page_push #(.MIG_GRP_SIZE(SLOTS)) migration (
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n), .src_addr(src), .dst_addr(dst),
        .new_addr_available(new_pair), .csr_aruser(6'h3), .csr_awuser(hp_awuser),
        .mig_done_cnt(migrations), .hppb_axi_r_ch(hp), .hppb_axi_w_ch(hp));
    wppprefetch_rw_pipeline_v2 prefetch (
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n), .wppp_axi_r_ch(wp), .wppp_axi_w_ch(wp),
        .csr_aruser('0), .csr_awuser('0), .start_address_i('0), .enable_prefetch_i(1'b1),
        .address_lower_i('0), .address_upper_i(34'h1000000), .enqueue_valid_i(enqueue),
        .enqueue_address_i(HINT), .enqueue_num_of_cl_i(16'(hint_lines)),
        .clst_d1_tvalid(1'b0), .clst_d1_tdata('0), .csr_flush_lut(1'b0),
        .addr_seen(1'b0), .abort_op(1'b0), .frvalid(1'b1), .frdata(1'b1),
        .prefetch_ok_cnt(pushes));

    typedef struct packed {logic [63:0] addr; logic [11:0] id; logic [5:0] user_bits;} request_t;
    request_t last_ar, last_aw, outstanding_w;
    logic [576:0] last_w;
    bit ar_stalled, aw_stalled, w_stalled, waiting_w;
    bit saw_w_stall, saw_aw_overlap, saw_ar_overlap, r_taken, b_taken;
    int cycle, pages, first_slot, hp_reads, hp_responses, hp_addresses, hp_writes, wp_reads, wp_writes;
    int peak_reserved, simultaneous, wp_aw_grants;
    logic [11:0] hp_queue[$], wp_queue[$], b_queue[$];
    bit read_seen[4096], returned[4096], write_seen[4096], b_seen[4096];
    bit stress, hp_only, always_ready, boundary, reset_case, restarted, randomized;
    bit reordered_hp, reordered_wp, reordered_b, batch_case, second_batch;
    logic [31:0] random_state = 0;
    string testname;

    function automatic logic [63:0] read_addr(logic [11:0] id);
        return (id[11] ? src_base : HINT) + 64 * int'(unsigned'(id[9:0]));
    endfunction

    function automatic logic [511:0] line_data(logic [63:0] addr);
        logic [511:0] data;
        for (int i = 0; i < 8; i++) data[i*64+:64] = addr ^ (64'h1020304050607081 * (i+1));
        return data;
    endfunction

    task automatic check(input logic condition, input string message);
        if (condition !== 1'b1) $fatal(1, "cycle %0d: %s", cycle, message);
    endtask

    // Drive at falling edges. Each response is generated only from a captured
    // request. Return queues are independent so different clients can reorder.
    task automatic drive_bus;
        bit serve_hp, serve_wp, offer_b;
        int index;
        enqueue = !hp_only && cycle == 12;
        new_pair = cycle == 0;
        mem.arready = always_ready || stress || cycle < 6 || cycle >= 40;
        mem.awready = always_ready || (stress ? cycle >= 700 : cycle >= 140);
        mem.wready = always_ready || cycle % 7 >= 3;
        serve_wp = stress || cycle >= 85;
        serve_hp = stress ? hp_reads >= (always_ready ? 32 : 128) : cycle >= 15;
        offer_b = 1;
        if (boundary) begin
            serve_hp = hp_reads >= 256;
            // Change the CSR while the first AW is stalled. The pending
            // packet keeps its original user bits; the next one samples 0x12.
            if (cycle == 640) hp_awuser = 6'h12;
            mem.awready = cycle == 650 || cycle >= 780;
            mem.wready = cycle >= 800;
        end
        if (reset_case) begin
            serve_hp = cycle >= 20 && cycle % 2 == 0;
            mem.awready = restarted && cycle >= 80;
        end
        if (randomized) begin
            // A reproducible schedule independent of simulator thread ordering.
            random_state ^= random_state << 13;
            random_state ^= random_state >> 17;
            random_state ^= random_state << 5;
            mem.arready = random_state[2:0] != 0;
            mem.awready = random_state[4] && cycle >= 750 && cycle % 431 >= 90;
            mem.wready = random_state[6] && cycle % 197 >= 17;
            serve_hp = random_state[8];
            serve_wp = random_state[9];
            offer_b = random_state[11:10] == 0;
        end
        if (!mem.rvalid || r_taken) begin
            mem.rvalid = 0;
            if (serve_wp && wp_queue.size() &&
                !(randomized && serve_hp && hp_queue.size() && random_state[12])) begin
                index = randomized ? random_state[31:16] % wp_queue.size() : 0;
                reordered_wp |= index != 0;
                mem.rid = wp_queue[index];
                wp_queue.delete(index);
                mem.rvalid = 1;
            end else if (serve_hp && hp_queue.size()) begin
                index = randomized ? random_state[31:16] % hp_queue.size() : 0;
                reordered_hp |= index != 0;
                mem.rid = hp_queue[index];
                hp_queue.delete(index);
                mem.rvalid = 1;
            end
            mem.rdata = line_data(read_addr(mem.rid));
        end
        if (!mem.bvalid || b_taken) begin
            mem.bvalid = offer_b && b_queue.size() > 0;
            if (mem.bvalid) begin
                index = randomized ? random_state[31:16] % b_queue.size() : 0;
                reordered_b |= index != 0;
                mem.bid = b_queue[index];
                b_queue.delete(index);
            end
        end
    endtask

    task automatic check_stalls;
        request_t ar, aw;
        ar = {mem.araddr,mem.arid,mem.aruser};
        aw = {mem.awaddr,mem.awid,mem.awuser};
        if (ar_stalled) check(mem.arvalid && ar === last_ar, "stalled AR changed before handshake");
        if (aw_stalled) check(mem.awvalid && aw === last_aw, "stalled AW changed before handshake");
        if (w_stalled) check(mem.wvalid && {mem.wdata,mem.wstrb,mem.wlast} === last_w, "stalled W changed");
        saw_ar_overlap |= hp.arvalid && wp.arvalid && !mem.arready;
        saw_aw_overlap |= hp.awvalid && wp.awvalid && !mem.awready;
        last_ar = ar;
        last_aw = aw;
        last_w = {mem.wdata,mem.wstrb,mem.wlast};
        ar_stalled = mem.arvalid && !mem.arready;
        aw_stalled = mem.awvalid && !mem.awready;
        w_stalled = mem.wvalid && !mem.wready;
    endtask

    task automatic observe_bus;
        logic [11:0] id;
        r_taken = mem.rvalid && mem.rready;
        b_taken = mem.bvalid && mem.bready;
        if (mem.arvalid && mem.arready) begin
            id = mem.arid;
            check(!$isunknown(id) && !read_seen[id] && mem.araddr === read_addr(id),
                  "duplicate AR or wrong source address/ID");
            read_seen[id] = 1;
            if (id[11]) begin
                check(id[10] && id[9:0] >= first_slot*64 && id[9:0] < (first_slot+pages)*64 &&
                      hp.arvalid && hp.arready, "wrong migration AR");
                hp_reads++;
                hp_queue.push_back(id);
            end else begin
                check(id < hint_lines && wp.arvalid && wp.arready, "wrong prefetch AR");
                wp_reads++;
                wp_queue.push_back(id);
            end
        end
        if (r_taken) begin
            id = mem.rid;
            check(read_seen[id] && !returned[id], "duplicate or unexpected R");
            returned[id] = 1;
            if (id[11]) begin
                check(hp.rvalid && hp.rready && hp.rid == {2'b00,id[9:0]}, "wrong migration R");
                hp_responses++;
            end else check(wp.rvalid && wp.rready && wp.rid == id, "wrong prefetch R");
        end
        if (mem.awvalid && mem.awready) begin
            id = mem.awid;
            check(!$isunknown(id) && !waiting_w && returned[id] && !write_seen[id],
                  "unexpected AW or owner advanced before W");
            check(mem.awaddr === (id[11] ? read_addr(id) - src_base + dst_base : read_addr(id)),
                  "wrong destination address for AWID");
            check(id[11] ? (hp.awvalid && hp.awready) : (wp.awvalid && wp.awready), "wrong AW grant");
            if (boundary && id[11])
                check(mem.awuser === (hp_addresses == 0 ? 6'h05 : 6'h12),
                      "HPPB AW user must belong to the captured line");
            if (id[11]) hp_addresses++;
            if (!id[11] && hp.awvalid && !hp.awready) wp_aw_grants++;
            outstanding_w = {mem.awaddr,id,mem.awuser};
            waiting_w = 1;
        end
        if (mem.wvalid) begin
            id = outstanding_w.id;
            check(waiting_w && mem.wdata === line_data(read_addr(id)) &&
                  mem.wstrb === '1 && mem.wlast, "W data/strobe/last differs from accepted AW");
            if (mem.wready) begin
                check(id[11] ? (hp.wvalid && hp.wready) : (wp.wvalid && wp.wready), "wrong W owner");
                waiting_w = 0;
                write_seen[id] = 1;
                if (id[11]) hp_writes++; else wp_writes++;
                b_queue.push_back(id);
            end else saw_w_stall = 1;
        end
        if (mem.bvalid && mem.bready) begin
            id = mem.bid;
            check(write_seen[id] && !b_seen[id] &&
                  (id[11] ? hp.bvalid && hp.bready : wp.bvalid && wp.bready), "unexpected B");
            b_seen[id] = 1;
        end
        check(hp_reads-hp_addresses inside {[0:256]}, "more reads reserved than FIFO slots");
        if (hp_reads-hp_addresses > peak_reserved) peak_reserved = hp_reads-hp_addresses;
        if (hp.arvalid && hp.arready && hp.awvalid && hp.awready) simultaneous++;
        check(!(migration.fifo_wrreq && migration.fifo_full), "HPPB wrote full FIFO");
        check(!(migration.fifo_rdreq && migration.fifo_empty), "HPPB read empty FIFO");
    endtask

    task automatic set_pairs;
        for (int i=0; i<SLOTS; i++) begin
            src[i] = i >= first_slot && i < first_slot+pages ? src_base + 4096*i : 0;
            dst[i] = i >= first_slot && i < first_slot+pages ? dst_base + 4096*i : 0;
        end
    endtask

    task automatic next_hp_batch;
        read_seen='{default:0}; returned='{default:0}; write_seen='{default:0}; b_seen='{default:0};
        hp_reads=0; hp_responses=0; hp_addresses=0; hp_writes=0; peak_reserved=0;
        ar_stalled=0; aw_stalled=0; w_stalled=0; r_taken=0; b_taken=0;
        src_base += 'h400000; dst_base += 'h400000;
        set_pairs();
    endtask

    // Model a common AXI reset: the fabric cancels outstanding transfers, but
    // the generated FIFO has no reset pin. Start a distinct batch immediately.
    task automatic reset_with_queued_lines;
        check(hp_responses>20 && hp_queue.size()>0 && hp_addresses==0 &&
              mem.awvalid && !mem.awready, "reset did not hit queued data and outstanding reads");
        rst_n=0;
        mem.rvalid=0; mem.bvalid=0; mem.arready=0; mem.awready=0; mem.wready=0;
        hp_queue.delete(); b_queue.delete();
        @(posedge clk);
        @(negedge clk);
        next_hp_batch();
        restarted=1; rst_n=1; cycle=0;
    endtask

    initial begin
        if ($test$plusargs("RUN_MUX_ENGINES")) testname = "RUN_MUX_ENGINES";
        else if ($test$plusargs("RUN_MUX_READY_BOTH")) testname = "RUN_MUX_READY_BOTH";
        else if ($test$plusargs("RUN_MUX_READY_HPPB_ONLY")) testname = "RUN_MUX_READY_HPPB_ONLY";
        else if ($test$plusargs("RUN_MUX_AR_STALL")) testname = "RUN_MUX_AR_STALL";
        else if ($test$plusargs("RUN_MUX_AW_STALL")) testname = "RUN_MUX_AW_STALL";
        else if ($test$plusargs("RUN_MUX_FIFO_CREDIT_ALONE")) testname = "RUN_MUX_FIFO_CREDIT_ALONE";
        else if ($test$plusargs("RUN_MUX_FIFO_CREDIT")) testname = "RUN_MUX_FIFO_CREDIT";
        else if ($test$plusargs("RUN_MUX_CREDIT_BOUNDARY")) testname = "RUN_MUX_CREDIT_BOUNDARY";
        else if ($test$plusargs("RUN_MUX_REPEAT_BATCH")) testname = "RUN_MUX_REPEAT_BATCH";
        else if ($test$plusargs("RUN_MUX_FIFO_RESET")) testname = "RUN_MUX_FIFO_RESET";
        else if ($test$plusargs("RUN_MUX_RANDOM_1")) begin testname="RUN_MUX_RANDOM_1"; random_state=32'hcd7b32e1; end
        else if ($test$plusargs("RUN_MUX_RANDOM_2")) begin testname="RUN_MUX_RANDOM_2"; random_state=32'h37a4165d; end
        else if ($test$plusargs("RUN_MUX_RANDOM_3")) begin testname="RUN_MUX_RANDOM_3"; random_state=32'h53cb8741; end
        else $fatal(1,"select a mux engine case");
        randomized = random_state != 0;
        boundary = testname == "RUN_MUX_CREDIT_BOUNDARY";
        reset_case = testname == "RUN_MUX_FIFO_RESET";
        always_ready = testname == "RUN_MUX_READY_BOTH" || testname == "RUN_MUX_READY_HPPB_ONLY";
        batch_case = testname == "RUN_MUX_REPEAT_BATCH";
        hp_only = batch_case || boundary || reset_case || testname == "RUN_MUX_FIFO_CREDIT_ALONE" || testname == "RUN_MUX_READY_HPPB_ONLY";
        hint_lines = randomized ? 97 : (always_ready ? 240 : 32);
        stress = hp_only || always_ready || randomized || testname == "RUN_MUX_FIFO_CREDIT";
        pages = randomized ? SLOTS : (stress ? 5 : 1);
        set_pairs();
        ctl.arvalid = 0; ctl.awvalid = 0; ctl.wvalid = 0; ctl.rready = 1; ctl.bready = 1;
        enqueue = 0; new_pair = 0;
        mem.arready = 0; mem.awready = 0; mem.wready = 0;
        mem.rvalid = 0; mem.rid = 0; mem.rresp = 0; mem.ruser = 0; mem.rlast = 1;
        mem.bvalid = 0; mem.bid = 0; mem.bresp = 0; mem.buser = 0;
        repeat (6) @(negedge clk);
        rst_n = 1;
        for (cycle=0; cycle<16000; cycle++) begin
            if (reset_case && !restarted && cycle==112) reset_with_queued_lines();
            drive_bus();
            @(posedge clk);
            check_stalls();
            observe_bus();
            if (boundary && cycle==630)
                check(hp_reads==256 && hp_responses==256 && hp_addresses==0 && migration.fifo_full,
                      "expected all 256 slots occupied before AW release");
            if (boundary && cycle==770)
                check(hp_reads==257 && hp_responses==257 && hp_addresses==1 && hp_writes==0,
                      "one accepted AW should release exactly one credit while W stalls");
            if (migrations == (second_batch ? 2 : 1) && pushes == (hp_only ? 0 : hint_lines) && !mem.bvalid && !b_queue.size()) begin
                check(hp_reads == pages*64 && hp_responses == hp_reads && hp_writes == hp_reads &&
                      wp_reads == wp_writes && wp_reads == pushes && !waiting_w, "incomplete scoreboard");
                foreach (read_seen[i]) check(read_seen[i] == b_seen[i], "missing B");
                if (!stress) check(saw_w_stall && saw_aw_overlap && saw_ar_overlap, "missing contention");
                if (batch_case && !second_batch) begin
                    check(peak_reserved==256 && hp_writes==320, "first batch did not fill and drain");
                    @(negedge clk);
                    second_batch=1;
                    first_slot=3; pages=2; // Reuse nonzero page IDs with new addresses and data.
                    next_hp_batch();
                    cycle=-1; // The next loop iteration pulses new_pair at cycle 0.
                    continue;
                end
                if (reset_case) check(restarted, "reset scenario did not run");
                if (testname=="RUN_MUX_READY_BOTH") check(wp_aw_grants>0, "missing WPPP write contention");
                if (randomized) check(reordered_hp && reordered_wp && reordered_b &&
                                      simultaneous>0 && peak_reserved==256, "missing randomized coverage");
                $display("completed: HPPB %0d lines, WPPP %0d lines; peak reserved=%0d concurrent AR/AW=%0d",
                         hp_writes,wp_writes,peak_reserved,simultaneous);
                $display("WPPP_TEST_PASS: %s",testname);
                $finish;
                break;
            end
            @(negedge clk);
        end
        if (cycle >= 16000)
            $fatal(1,"timeout: hp AR/R/W %0d/%0d/%0d, wp AR/W %0d/%0d done/pushes %d/%d",
                   hp_reads,hp_responses,hp_writes,wp_reads,wp_writes,migrations,pushes);
    end
endmodule
