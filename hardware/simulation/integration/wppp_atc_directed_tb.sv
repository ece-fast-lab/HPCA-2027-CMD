`timescale 1ns/1ps
// Focused tests use the production cache/FIFO IP, full 4x16384x8 geometry,
// and public translation-stage ports. Hierarchical observations only establish
// that an externally driven corner case was reached; no DUT state is forced.
module wppp_atc_directed_tb #(
    parameter int TEST_LATENCY = 440
);
    localparam int WARM_HIT_CYCLES = wppp_atc_config::WARM_HIT_CYCLES;
    localparam int LOOKUP_TO_RESERVATION = WARM_HIT_CYCLES - 1;
    logic clk = 0;
    always #1.25 clk = ~clk;
    logic rst_n = 0;
    logic hint_valid = 0, hint_invalid = 0, hint_sel = 0;
    logic [63:0] hint_address = 0;
    logic [15:0] hint_count = 0;
    logic [63:0] translation_offset = 64'h10000000;
    logic [63:0] pa_start = 0, pa_span = 64'h0001000000000000;
    logic flush_req = 0, ready0 = 1, ready1 = 1;
    wire out_valid, out_sel, flush_busy;
    wire [63:0] out_address, status;
    wire [15:0] out_count;
    wire [63:0] stats [0:16];
    int emissions = 0, simultaneous_reuse = 0, fill_lookup_stalls = 0;
    int cycle_number=0, first_allocation_cycle=-1, first_release_cycle=-1, first_commit_cycle=-1;
    int expected_fill_edges [$];
    int checked_fills = 0;
    logic [63:0] observed_addr [$];
    logic [15:0] observed_count [$];
    logic observed_sel [$];
    string test_name;
    wppp_translation_stage #(.TRANSLATION_LATENCY(TEST_LATENCY)) dut (
        .clk(clk), .rst_n(rst_n), .hint_valid_i(hint_valid),
        .hint_invalid_i(hint_invalid), .hint_sel_i(hint_sel),
        .hint_address_i(hint_address), .hint_count_i(hint_count),
        .translation_offset_i(translation_offset),
        .pa_range_start_i(pa_start), .pa_range_span_i(pa_span),
        .flush_req_i(flush_req), .engine0_ready_i(ready0), .engine1_ready_i(ready1),
        .hint_valid_o(out_valid), .hint_sel_o(out_sel), .hint_address_o(out_address),
        .hint_count_o(out_count), .flush_busy_o(flush_busy), .status_o(status), .stats_o(stats)
    );
    always @(posedge clk) begin
        cycle_number++;
        if (rst_n && test_name == "RUN_ATC_MAX_HINT") begin
            if (dut.TRANSLATED.mshr_allocate_event)
                expected_fill_edges.push_back(cycle_number + TEST_LATENCY);
            if (dut.TRANSLATED.mshr_release_event) begin
                check(expected_fill_edges.size() > 0, "extra timer return");
                check(expected_fill_edges.pop_front() == cycle_number, "fill returned on the wrong edge");
                check(dut.TRANSLATED.cache_insert_vpn === 36'h30000 + 36'(checked_fills) &&
                      dut.TRANSLATED.cache_insert_ppn === 40'h20000 + 40'(checked_fills),
                      "timer wrap returned the wrong page mapping");
                checked_fills++;
            end
        end
        if (rst_n && flush_req)
            check(!dut.TRANSLATED.cache_insert_valid, "timer offered a fill on the flush edge");
        if(rst_n && dut.TRANSLATED.mshr_allocate_event && first_allocation_cycle<0)
            first_allocation_cycle=cycle_number;
        if(rst_n && dut.TRANSLATED.mshr_release_event && first_release_cycle<0)
            first_release_cycle=cycle_number;
        if(rst_n && dut.TRANSLATED.cache_insert_commit && first_commit_cycle<0)
            first_commit_cycle=cycle_number;
        if (rst_n && dut.TRANSLATED.mshr_allocate_event && dut.TRANSLATED.mshr_release_event) begin
            simultaneous_reuse++;
            if (test_name == "RUN_ATC_TIMER_REUSE")
                check(dut.TRANSLATED.allocation_record.set_index == dut.TRANSLATED.due_fill.set_index &&
                      dut.TRANSLATED.allocation_record.way != dut.TRANSLATED.due_fill.way,
                      "expected simultaneous release and reservation in different ways of one set");
        end
        if (rst_n && dut.TRANSLATED.cache_lookup_valid && !dut.TRANSLATED.cache_lookup_ready && !flush_busy)
            fill_lookup_stalls++;
        if (rst_n && out_valid && (out_sel ? ready1 : ready0)) begin
            emissions++;
            observed_addr.push_back(out_address);
            observed_count.push_back(out_count);
            observed_sel.push_back(out_sel);
        end
    end
    task automatic check(input bit condition, input string detail);
        if (!condition) begin
            $display("WPPP_CHECK_ERROR: %s: %s", test_name, detail);
            $fatal(1, "WPPP_TEST_FAIL: %s", test_name);
        end
    endtask
    task automatic cycles(input int n);
        repeat(n) @(negedge clk);
    endtask
    task automatic send_hint(input logic [63:0] address, input int count, input bit sel=0);
        @(negedge clk);
        hint_valid=1; hint_address=address; hint_count=16'(count); hint_sel=sel;
        @(negedge clk);
        hint_valid=0; hint_address=0; hint_count=0;
    endtask
    task automatic initialize;
        cycles(5); rst_n=1;
        check(dut.CACHE_BANKS == 4 && dut.CACHE_SETS == 16384 && dut.CACHE_WAYS == 8 &&
              dut.TRANSLATED.cache_inst.TAG_WIDTH == 20, "wrong production ATC geometry");
        cycles(16383);
        check(flush_busy, "POR sweep released early");
        cycles(1);
        check(!flush_busy, "POR sweep took more than 16384 rows");
        cycles(5);
        check(status[0], "initial full-geometry cache sweep did not finish");
    endtask
    task automatic timer_reuse;
        send_hint(64'h20000000, 1);
        cycles(TEST_LATENCY-2);
        send_hint(64'h20021000, 1, 1);
        cycles(2*TEST_LATENCY+20);
        check(simultaneous_reuse==1, $sformatf("timer collision not reached: %0d", simultaneous_reuse));
        check(stats[3]==2, "two unique misses must be admitted");
        check(first_release_cycle-first_allocation_cycle==TEST_LATENCY,
              "first translation fill request did not occur at programmed delay");
        check(first_commit_cycle-first_allocation_cycle==TEST_LATENCY+1,
              "first cache insertion did not commit one cycle after fill request");
        $display("WPPP_ATC_LATENCY: fill_request=%0d cycles, cache_commit=%0d cycles, clock_period=2.5ns",
                 first_release_cycle-first_allocation_cycle,first_commit_cycle-first_allocation_cycle);
        if ($test$plusargs("EXPECT_TIMER_REUSE_BUG")) begin
            check(stats[4]==1 && status[16:8]==1, "baseline did not retain the orphaned second miss");
            $display("WPPP_REPRODUCED: RUN_ATC_TIMER_REUSE");
            $finish;
        end
        check(stats[4]==2, $sformatf("timer reuse lost a fill: expected 2, actual %0d",stats[4]));
        check(status[16:8]==0, "timer reuse left orphaned outstanding translation");
        send_hint(64'h20000000,1); send_hint(64'h20021000,1,1); cycles(30);
        check(emissions==2, "both completed translations must hit");
        check(observed_addr[0]==64'h10000000 && observed_addr[1]==64'h10021000,
              "timer reuse returned wrong translated address");
        // Repeat a cold page so lookup reaches the cache in its fill cycle.
        // Same-set fill arbitration must stall the lookup and then report hit.
        send_hint(64'h60000000,1);
        cycles(TEST_LATENCY + LOOKUP_TO_RESERVATION - 2);
        send_hint(64'h60000000,1);
        cycles(40);
        check(fill_lookup_stalls>=2, "simultaneous same-set fill/lookup was not arbitrated");
        check(stats[1]==3 && stats[3]==3 && stats[2]==0 && emissions==3,
              "lookup overlapping fill must observe new mapping without redundant miss");
        expect_fragment(2,64'h50000000,1);
    endtask

    task automatic expect_fragment(input int index, input logic [63:0] address,
                                   input int count, input bit sel=0);
        check(index < emissions, $sformatf("missing fragment %0d, have %0d",index,emissions));
        check(observed_addr[index] === address && observed_count[index] === 16'(count) &&
              observed_sel[index] === sel,
              $sformatf("fragment %0d expected PA=%h count=%0d sel=%0d got PA=%h count=%0d sel=%0d",
                        index,address,count,sel,observed_addr[index],observed_count[index],observed_sel[index]));
    endtask
    task automatic settle;
        cycles(TEST_LATENCY+60);
        check(status[16:8]==0, "outstanding translations did not retire");
    endtask
    task automatic flush_cache;
        @(negedge clk); flush_req=1;
        @(negedge clk); flush_req=0;
        cycles(16383);
        check(flush_busy, "flush released early");
        cycles(1);
        check(!flush_busy, "flush did not sweep in parallel");
        cycles(5);
        check(status[2], "flush completion status missing");
    endtask
    task automatic pages;
        for(int i=0;i<3;i++) send_hint(64'h20000000+(64'(i)<<12),1);
        settle();
        check(emissions==0 && stats[4]==3,"cold fragments must fill without emitting");
        send_hint(64'h20000100,16); cycles(30);
        expect_fragment(0,64'h10000100,16);
        send_hint(64'h20000fc0,2,1); cycles(30);
        expect_fragment(1,64'h10000fc0,1,1); expect_fragment(2,64'h10001000,1,1);
        send_hint(64'h20000fc0,66); cycles(40);
        expect_fragment(3,64'h10000fc0,1); expect_fragment(4,64'h10001000,64);
        expect_fragment(5,64'h10002000,1);
        send_hint(64'h20010000,1); send_hint(64'h20012000,1); settle();
        send_hint(64'h20010fc0,66,1); cycles(40);
        expect_fragment(6,64'h10010fc0,1,1); expect_fragment(7,64'h10012000,1,1);
        check(emissions==8,"mixed hit/miss must skip only the cold middle page");
        settle(); send_hint(64'h20010fc0,66,1); cycles(40);
        expect_fragment(8,64'h10010fc0,1,1); expect_fragment(9,64'h10011000,64,1);
        expect_fragment(10,64'h10012000,1,1);
        check(stats[1]==6 && stats[4]==6 && emissions==11,"page split hit/miss accounting mismatch");
    endtask
    task automatic max_hint;
        send_hint(64'h30000fc0,65535);
        cycles(1025 * (LOOKUP_TO_RESERVATION + 1) + TEST_LATENCY + 30);
        check(stats[1]==1025 && stats[3]==1025 && stats[4]==1025,
              $sformatf("max hint expected 1025 cold pages: miss %0d unique %0d fill %0d",stats[1],stats[3],stats[4]));
        check(emissions==0 && stats[6]==0 && stats[8]==0 && stats[9]==0,"max hint dropped/misclassified work");
        send_hint(64'h30000fc0,65535,1); cycles(1025 * (WARM_HIT_CYCLES + 1) + 30);
        check(emissions==1025,"max hint must emit 1025 page fragments");
        check(checked_fills == 1025 && expected_fill_edges.size() == 0, "missing timed fills");
        expect_fragment(0,64'h20000fc0,1,1);
        for(int i=1;i<1025;i++) expect_fragment(i,64'h20000000+(64'(i)<<12),(i==1024)?62:64,1);
    endtask
    function automatic logic [63:0] collision_va(input int i);
        return ((64'h40000 ^ (64'(i)<<5) ^ 64'(i))<<12);
    endfunction
    task automatic mshr;
        int release_cycle, fifo_to_lookup_cycles;
        logic [63:0] drops_before, cancels_before;
        for(int i=0;i<9;i++) send_hint(collision_va(i),1);
        send_hint(collision_va(0),1); cycles(100);
        check(stats[1]==10 && stats[3]==8 && stats[2]==1 && stats[8]==1,
              $sformatf("same-set MSHR expected miss 10, unique 8, coalesce 1, drop 1 got %0d %0d %0d %0d",
                         stats[1],stats[3],stats[2],stats[8]));
        check(status[16:8]==8 && status[32:24]==8,"MSHR occupancy/highwater incorrect");
        settle(); check(stats[4]==8,"all eight admitted MSHRs must fill");
        for(int i=0;i<8;i++) send_hint(collision_va(i),1);
        cycles(100);
        for(int i=0;i<8;i++) expect_fragment(i,collision_va(i)-translation_offset,1);
        send_hint(collision_va(8),1); settle();
        check(stats[4]==9 && stats[3]==9,"MSHR capacity must recover after fill");

        // Fill a new hashed set. Look up its ninth VPN while all ways are
        // occupied, then let the oldest VPN retire before miss classification.
        send_hint(collision_va(0) + 64'h10000000, 1);
        fifo_to_lookup_cycles = cycle_number;
        while (!dut.TRANSLATED.cache_lookup_valid) @(negedge clk);
        fifo_to_lookup_cycles = cycle_number - fifo_to_lookup_cycles;
        do @(negedge clk); while (!dut.TRANSLATED.mshr_allocate_event);
        release_cycle = cycle_number + 1 + TEST_LATENCY;
        for (int i = 1; i < 8; i++)
            send_hint(collision_va(i) + 64'h10000000, 1);
        // Aim for lookup acceptance two edges before the release. send_hint
        // takes two falling edges, and acceptance is on the next rising edge.
        while (cycle_number < release_cycle - 5 - fifo_to_lookup_cycles) @(negedge clk);
        send_hint(collision_va(8) + 64'h10000000, 1);
        do @(posedge clk); while (!(dut.TRANSLATED.cache_lookup_valid &&
                                    dut.TRANSLATED.cache_lookup_ready));
        check(status[16:8] == 8, $sformatf("ninth lookup occupancy %0d, expected 8 before release %0d at cycle %0d",
              status[16:8], release_cycle, cycle_number));
        do @(posedge clk); while (!dut.TRANSLATED.miss_event);
        check(status[16:8] == 7 && !dut.TRANSLATED.mshr_allocate_event,
              "miss classified before the way was released or bypassed the reservation stage");
        @(posedge clk);
        check(dut.TRANSLATED.mshr_allocate_event, "freed way was not reserved on the next edge");
        settle();
        check(stats[3] == 18 && stats[4] == 18 && stats[8] == 1,
              "in-flight MSHR set read lost or duplicated a fill");

        // Flush immediately after the miss has committed to the table and timer.
        send_hint(64'h71ffe000, 1);
        do @(posedge clk); while (!dut.TRANSLATED.mshr_allocate_event);
        flush_cache();
        settle();
        check(status[16:8] == 0 && stats[11] == 1 && stats[4] == 18,
              "flush of reserved slot leaked a fill or lost cancellation");
        send_hint(64'h71ffe000, 1);
        settle();
        send_hint(64'h71ffe000, 1);
        cycles(20);
        check(stats[3] == 20 && stats[4] == 19, "reserved slot could not be reused");
        expect_fragment(emissions-1, 64'h61ffe000, 1);

        // Flush between selection and commit. This is an active hint, with
        // neither an outstanding MSHR nor a timer record to cancel.
        drops_before = stats[10];
        cancels_before = stats[11];
        send_hint(64'h72ffe000, 1);
        do @(posedge clk); while (!dut.TRANSLATED.miss_event);
        check(!dut.TRANSLATED.mshr_allocate_event, "table written on miss classification");
        flush_cache();
        settle();
        check(stats[3] == 20 && stats[4] == 19 && status[16:8] == 0 &&
              stats[10] == drops_before + 1 && stats[11] == cancels_before,
              "flush committed the pending reservation or miscounted it");
        send_hint(64'h72ffe000, 1); send_hint(64'h72ffe000, 1);
        settle();
        check(stats[3] == 21 && stats[4] == 20 && stats[2] == 2,
              "retry after flush or duplicate miss produced an extra reservation");
        send_hint(64'h72ffe000, 1); cycles(20);
        expect_fragment(emissions-1, 64'h62ffe000, 1);
    endtask

    task automatic minimum_latency;
        check(TEST_LATENCY == 1, "minimum-latency test must elaborate a one-slot wheel");
        for (int i = 0; i < 4; i++)
            send_hint(collision_va(i), 1);
        settle();
        check(first_release_cycle == first_allocation_cycle + 1 &&
              first_commit_cycle == first_allocation_cycle + 2,
              "one-slot wheel returned the mapping on the wrong edge");
        check(stats[3] == 4 && stats[4] == 4 && emissions == 0, "one-slot fills lost");
        for (int i = 0; i < 4; i++)
            send_hint(collision_va(i), 1);
        settle();
        check(emissions == 4 && stats[3] == 4, "one-slot fills returned stale mappings");
        for (int i = 0; i < 4; i++)
            expect_fragment(i, collision_va(i)-translation_offset, 1);
    endtask
    task automatic replacement;
        // The highest bank/row is shared; toggling VA[28] changes only the tag.
        for(int i=0;i<9;i++) begin
            send_hint(64'h2ffff000+(64'(i)<<28),1); settle();
        end
        for(int i=1;i<9;i++) send_hint(64'h2ffff000+(64'(i)<<28),1);
        cycles(100);
        check(emissions==8,"eight newest same-set translations must remain resident");
        for(int i=1;i<9;i++) expect_fragment(i-1,64'h1ffff000+(64'(i)<<28),1);
        send_hint(64'h2ffff000,1); cycles(30);
        check(stats[1]==10 && emissions==8,"round-robin must evict first of nine tags");
        settle(); send_hint(64'h3ffff000,1); send_hint(64'h2ffff000,1); cycles(40);
        check(stats[1]==11 && emissions==9,"reinsertion must advance round-robin pointer");
        expect_fragment(8,64'h1ffff000,1);
        // Neighboring bank and the highest supported VPN tag bit remain distinct.
        send_hint(64'h20001000,1); send_hint(64'h0000800020001000,1); settle();
        send_hint(64'h20001000,1,1); send_hint(64'h0000800020001000,1,1); cycles(40);
        expect_fragment(9,64'h10001000,1,1); expect_fragment(10,64'h0000800010001000,1,1);
    endtask
    task automatic range_checks;
        logic [63:0] old_reject, old_invalid, old_unique;
        send_hint(64'h20000000,1); settle();
        pa_start=64'h10000100; pa_span=64'd64;
        send_hint(64'h20000100,1); send_hint(64'h200000c0,1);
        send_hint(64'h20000140,1); send_hint(64'h20000100,2); cycles(60);
        expect_fragment(0,64'h10000100,1);
        check(emissions==1 && stats[5]==3,"range boundary must accept exact fit and reject complete oversize fragment");
        pa_span=0; send_hint(64'h20000100,1); cycles(20);
        pa_start=64'hffffffffffffffc0; pa_span=128;
        send_hint(64'h20000100,1); cycles(20);
        check(stats[5]==5 && emissions==1,"zero-span/overflow PA windows must reject");
        old_unique=stats[3];
        translation_offset=64'h10000001; send_hint(64'h20010000,1); cycles(20);
        translation_offset=64'h30000000; send_hint(64'h20010000,1); cycles(20);
        translation_offset=64'h0010000000000000; send_hint(64'h20010000,1); cycles(20);
        check(stats[5]==8 && stats[3]==old_unique,"invalid translation offsets must reject before admission");
        translation_offset=64'h10000000;
        old_invalid=stats[6];
        send_hint(64'h20000001,1); send_hint(64'h0001000020000000,1);
        send_hint(64'h20000000,0); send_hint(64'h0000ffffffffffc0,2);
        cycles(20);
        check(stats[6]==old_invalid+4 && stats[3]==old_unique,"malformed/overflowing VA hints must be rejected");
        pa_start=0; pa_span=64'h0001000000000000;
        send_hint(64'h0000ffffffffffc0,1); settle();
        send_hint(64'h0000ffffffffffc0,1); cycles(30);
        expect_fragment(1,64'h0000ffffefffffc0,1);
        check(stats[6]==old_invalid+4, "VA range ending exactly at 2^48 must remain valid");
        // The last byte and the exclusive end differ by one at the page edge.
        pa_start=64'h10000000; pa_span=4096;
        send_hint(64'h20000000,64); cycles(20);
        expect_fragment(2,64'h10000000,64);
        old_reject=stats[5]; pa_span=4095;
        send_hint(64'h20000fc0,1); cycles(20);
        check(emissions==3 && stats[5]==old_reject+1,
              "a window ending one byte short must reject the last cache line");
    endtask
    task automatic flush_checks;
        logic [63:0] fill_before, miss_before, drops_before;
        logic [63:0] cancelled_before, va;
        // For default 440, exercise a timer slot beyond the old 8-bit sweep.
        if(TEST_LATENCY>300) begin
            while(dut.TRANSLATED.timer_ptr!=300) @(negedge clk);
        end
        send_hint(64'h20000000,1); send_hint(64'h20001000,1); cycles(30);
        check(status[16:8]==2,"pending flush setup did not admit two translations");
        fill_before=stats[4];
        @(negedge clk); flush_req=1;
        @(negedge clk); flush_req=0;
        send_hint(64'h20002000,1);
        wait(!flush_busy); cycles(2*TEST_LATENCY+20);
        check(stats[4]==fill_before && status[16:8]==0 && emissions==0,
              "flush must cancel timer entries including slots above 255");
        check(stats[11]==2 && stats[10]>=1,"flush cancellation/drop accounting mismatch");
        send_hint(64'h20000000,1); settle();
        ready0=0; send_hint(64'h20000000,1);
        cycles(30);
        check(dut.TRANSLATED.hint_state==dut.TRANSLATED.HINT_EMIT,"blocked emit state not reached");
        repeat (32) send_hint(64'h20000040, 1);
        cycles(3);
        check(dut.TRANSLATED.hint_fifo_full, "flush test did not fill the hint FIFO");
        drops_before = stats[10];
        fill_before = stats[4];
        @(negedge clk);
        flush_req = 1; hint_valid = 1; hint_address = 64'h20000080; hint_count = 1;
        @(negedge clk);
        check(stats[10] == drops_before, "flush counter advanced before its registered delta");
        flush_req = 0;
        @(negedge clk);
        check(stats[10] == drops_before + 34, "flush lost a queued, active or arriving hint");
        @(negedge clk);
        check(stats[10] == drops_before + 35, "first consecutive drop was lost");
        hint_address = 64'h20000081; // Malformed hint during flush.
        @(negedge clk);
        check(stats[10] == drops_before + 36, "second consecutive drop was lost");
        hint_valid = 0; hint_count = 0;
        @(negedge clk);
        check(stats[10] == drops_before + 36, "malformed hint counted as a flush drop");
        wait (!flush_busy); ready0 = 1; cycles(2*TEST_LATENCY+20);
        check(status[2] && stats[10] == drops_before + 36, "flush completion exposed the wrong count");
        check(emissions==0 && stats[4]==fill_before,"flush leaked blocked or queued pre-engine work");
        miss_before=stats[1]; send_hint(64'h20000000,1); cycles(30);
        check(stats[1]==miss_before+1 && emissions==0,"flushed cache entry must miss");
        settle(); send_hint(64'h20000000,1); cycles(30);
        expect_fragment(0,64'h10000000,1);

        // Cancel exactly on the read-ahead edge, then on the acceptance edge.
        for (int lead = 1; lead >= 0; lead--) begin
            va = 64'h42000000 + (64'(lead) << 12);
            fill_before = stats[4];
            cancelled_before = stats[11];
            send_hint(va, 1);
            do @(posedge clk); while (!dut.TRANSLATED.mshr_allocate_event);
            repeat (TEST_LATENCY - 1 - lead) @(posedge clk);
            flush_cache();
            check(stats[4] == fill_before && stats[11] == cancelled_before + 1 &&
                  status[16:8] == 0, "flush leaked a prefetched record");
            send_hint(va, 1);
            settle();
            send_hint(va, 1);
            cycles(20);
            check(stats[4] == fill_before + 1, "refill after cancellation failed");
            expect_fragment(emissions-1, va-translation_offset, 1);
        end
    endtask
    task automatic fill_phases;
        logic [63:0] va, before_fill, before_unique;
        int before_emissions;
        for(int phase=-LOOKUP_TO_RESERVATION;phase<=3;phase++) begin
            va=64'h70000000+(64'(phase+LOOKUP_TO_RESERVATION)<<12);
            before_fill=stats[4]; before_unique=stats[3]; before_emissions=emissions;
            send_hint(va,1);
            // Offset by the lookup-to-reservation delay to place the next cache
            // request immediately before, during, or after the delayed fill.
            cycles(TEST_LATENCY + LOOKUP_TO_RESERVATION - 2 + phase);
            send_hint(va,1);
            settle();
            $display("WPPP_ATC_FILL_PHASE: offset=%0d unique=%0d fills=%0d emitted=%0d",
                     phase,stats[3]-before_unique,stats[4]-before_fill,emissions-before_emissions);
            if($test$plusargs("EXPECT_FILL_RACE_BUG") && phase==-1) begin
                check(stats[3]==before_unique+2 && stats[4]==before_fill+2,
                      "baseline did not duplicate the translation across lookup/fill race");
                $display("WPPP_REPRODUCED: RUN_ATC_FILL_PHASES");
                $finish;
            end
            check(stats[3]==before_unique+1 && stats[4]==before_fill+1,
                  $sformatf("fill overlap phase %0d allocated or inserted duplicate translation",phase));
            for(int i=before_emissions;i<emissions;i++) expect_fragment(i,va-translation_offset,1);
            before_emissions=emissions;
            send_hint(va,1); cycles(30);
            check(emissions==before_emissions+1,"completed translation must hit after overlap");
            expect_fragment(before_emissions,va-translation_offset,1);
        end
    endtask
    // 16 tags per bank at the old 128 MiB alias distance alternate
    // between two eight-way rows. A 1 GiB cache would thrash here.
    task automatic capacity;
        logic [63:0] base, va;
        int seen;
        for (int bank=0; bank<4; bank++) begin
            base = 64'h30000000 + (64'(bank) << 12);
            seen = emissions;
            for (int i=0; i<16; i++) begin
                send_hint(base + (64'(i) << 27), 1);
                settle();
            end
            check(emissions == seen, "false hit during capacity warmup");
            for (int i=0; i<16; i++) begin
                va = base + (64'(i) << 27);
                send_hint(va, 1, i[0]); cycles(20);
                expect_fragment(seen+i, va-translation_offset, 1, i[0]);
            end
            check(emissions==seen+16, "capacity replay missed a resident page");
            send_hint(base + (64'd16 << 27), 1); settle();
            check(emissions==seen+16, "seventeenth tag must miss");
            for (int i=1; i<=16; i++) begin
                va = base + (64'(i) << 27);
                send_hint(va,1); cycles(20);
                expect_fragment(seen+15+i, va-translation_offset, 1);
            end
            send_hint(base,1); settle();
            check(emissions==seen+32, "wrong victim at 256 MiB stride");
        end
        check(stats[0]==128 && stats[1]==72 && stats[4]==72,"bank alias hit/miss/fill mismatch");
        flush_cache();
        translation_offset=64'h20000000;
        for (int bank=0; bank<4; bank++) send_hint(64'h30000000 + (bank<<12),1);
        settle();
        check(emissions==128 && stats[4]==76,"stale translation survived remap");
        for (int bank=0; bank<4; bank++) send_hint(64'h30000000 + (bank<<12),1);
        cycles(65);
        for (int bank=0; bank<4; bank++) expect_fragment(128+bank,64'h10000000+(bank<<12),1);
        check(emissions==132,"missing remapped address");
    endtask

    // Every alignment of each vector length, including 3 -> 0 rollover.
    task automatic vector_splits;
        logic [63:0] base, va;
        int length, first, seen, cold;
        bit engine;
        base = 64'h50000000;
        for (int i=0;i<5;i++) send_hint(base+(i<<12),1);
        settle();
        check(stats[4]==5 && !emissions, "vector warmup");
        for(int d=0;d<2;d++) begin
            length = d ? 17 : 9;
            for(int b=0;b<4;b++) for(int offset=0;offset<64;offset++) begin
                va = base + (b<<12) + (offset<<6);
                first = (offset+length>64) ? 64-offset : length;
                seen = emissions;
                engine = offset[0]^b[0];
                send_hint(va,length,engine);
                cycles(40);
                expect_fragment(seen,va-translation_offset,first,engine);
                if (first<length)
                    expect_fragment(seen+1,va-translation_offset+64*first,length-first,engine);
                check(emissions==seen+1+(first<length), "extra vector fragment");
            end
        end
        // Fresh pairs on distinct rows exercise all four hit/miss combinations.
        for(int mask=0;mask<4;mask++) begin
            va = 64'h70003fc0 + (mask<<14);
            if (mask[0]) send_hint(va,1);
            if (mask[1]) send_hint(va+64,1);
            settle();
            seen=emissions; cold=stats[1];
            send_hint(va,17,1); settle();
            if (mask[0]) expect_fragment(seen++,va-translation_offset,1,1);
            if (mask[1]) expect_fragment(seen++,va+64-translation_offset,16,1);
            check(emissions==seen && stats[1]==cold+2-int'(mask[0])-int'(mask[1]),
                  "mixed fragments lost, duplicated or counted twice");
        end
        check(stats[5]==0 && stats[6]==0 && stats[7]==0, "vector rejected or dropped");
    endtask

    task automatic hit_latency;
        int before_flush;
        logic [63:0] va;
        // Distinct payloads, alternating engines, and all bank-select values.
        for (int i = 0; i < 4; i++)
            send_hint(64'h21000040 + (i << 12), 2);
        settle();
        for (int i = 0; i < 8; i++) begin
            va = 64'h21000040 + ((i & 3) << 12);
            send_hint(va, 2, i[2]);
            do @(posedge clk); while (!(dut.TRANSLATED.cache_lookup_valid &&
                                        dut.TRANSLATED.cache_lookup_ready));
            // Sample handshakes at rising edges, before nonblocking updates.
            for (int edge_offset = 0; edge_offset < WARM_HIT_CYCLES; edge_offset++) begin
                check(!out_valid, "engine accepted the warm lookup before the target edge");
                @(posedge clk);
            end
            check(out_valid && out_sel == i[2] && out_address == va-translation_offset &&
                  out_count == 2, "wrong or missing engine transfer at the target edge");
        end
        cycles(2);
        check(emissions == 8, "warm lookups must emit exactly once");
        $display("WPPP_ATC_HIT_LATENCY: accepted lookup to ready engine = %0d cycles", WARM_HIT_CYCLES);
        // Cancel an in-flight hit at each new response boundary, before it emits.
        for (int age = 1; age <= WARM_HIT_CYCLES; age++) begin
            send_hint(va, 1); settle(); // rewarm after the previous flush
            before_flush = emissions;
            send_hint(va, 1);
            do @(posedge clk); while (!(dut.TRANSLATED.cache_lookup_valid &&
                                        dut.TRANSLATED.cache_lookup_ready));
            repeat (age - 1) @(posedge clk);
            flush_cache();
            check(emissions == before_flush, "flush leaked a pipelined response");
        end
    endtask

    task automatic ready_race;
        send_hint(64'h20000000,1); settle();
        send_hint(64'h20000000,1);
        while(!out_valid) @(negedge clk);
        // A consumer can withdraw its queue-ready before the accepting edge.
        // The fragment must remain owned by translation until ready returns.
        ready0=0; cycles(8);
        check(emissions==0, "fragment was consumed despite selected-engine backpressure");
        ready0=1; cycles(30);
        check(emissions==1, "ready transition lost or duplicated the pending fragment");
        expect_fragment(0,64'h10000000,1);
    endtask
    task automatic pressure;
        send_hint(64'h20000000,1); settle();
        ready0=0; send_hint(64'h20000000,1); cycles(30);
        check(dut.TRANSLATED.hint_state==dut.TRANSLATED.HINT_EMIT,"pressure setup did not block selected engine");
        @(negedge clk);
        for(int i=1;i<=64;i++) begin
            hint_valid=1; hint_address=64'h20000000+64'(i*64); hint_count=1; hint_sel=0;
            @(negedge clk);
        end
        hint_valid=0; hint_address=0; hint_count=0; cycles(10);
        check(emissions==0 && stats[7]==32,"full decoded FIFO must drop exactly 32 excess hints");
        check(stats[12]>=32 && stats[14]==1,"FIFO full cycles/episode accounting mismatch");
        ready0=1; cycles(400);
        check(emissions==33,"blocked fragment and 32 queued hints must drain exactly once");
        for(int i=0;i<33;i++) expect_fragment(i,64'h10000000+64'(i*64),1);
        ready0=0; send_hint(64'h20000080,1,1); cycles(30);
        expect_fragment(33,64'h10000080,1,1);
        check(emissions==34,"other engine readiness must be independent");
    endtask

    // Exercise the actual held-bus CDC with unrelated clocks and counter words
    // that carry independent check relationships across all 64 bits.
    logic dst_clk=0;
    always #1.85 dst_clk=~dst_clk;
    logic [63:0] cdc_sequence=0;
    wire [63:0] pattern_src[0:3];
    wire [63:0] pattern_dst[0:3];
    wire [63:0] stage_dst[0:16];
    int coherent_snapshots=0;
    logic [63:0] previous_snapshot=0;
    assign pattern_src[0]=cdc_sequence;
    assign pattern_src[1]=~cdc_sequence;
    assign pattern_src[2]=cdc_sequence ^ 64'hc35a96f001234567;
    assign pattern_src[3]=cdc_sequence+64'h00000001ffffffff;
    always @(posedge clk) if(!rst_n) cdc_sequence<=0;
        else cdc_sequence<=cdc_sequence+64'h0000000100000001;
    wppp_stats_cdc #(.STATS_COUNT(4),.SNAPSHOT_LOG2_CYCLES(4)) patterned_cdc (
        .src_clk(clk),.src_rst_n(rst_n),.src_stats(pattern_src),
        .dst_clk(dst_clk),.dst_rst_n(rst_n),.dst_stats(pattern_dst));
    wppp_stats_cdc #(.STATS_COUNT(17)) stage_cdc (
        .src_clk(clk),.src_rst_n(rst_n),.src_stats(stats),
        .dst_clk(dst_clk),.dst_rst_n(rst_n),.dst_stats(stage_dst));
    always @(negedge dst_clk) begin
        if(rst_n && test_name=="RUN_ATC_STATS_CDC" && pattern_dst[0]!=0) begin
            check(pattern_dst[1]===~pattern_dst[0] &&
                  pattern_dst[2]===(pattern_dst[0]^64'hc35a96f001234567) &&
                  pattern_dst[3]===(pattern_dst[0]+64'h00000001ffffffff),
                  "CDC snapshot tore across counter bits/words");
            if(pattern_dst[0]!=previous_snapshot) coherent_snapshots++;
            previous_snapshot=pattern_dst[0];
        end
    end
    task automatic stats_cdc_checks;
        send_hint(64'h20000000,1); send_hint(64'h20000000,1); settle();
        send_hint(64'h20000000,1); cycles(200);
        check(coherent_snapshots>20,"CDC did not deliver repeated asynchronous snapshots");
        for(int i=0;i<17;i++) check(stage_dst[i]===stats[i],$sformatf("CSR snapshot counter %0d stale",i));
        check(stage_dst[0]==1 && stage_dst[1]==2 && stage_dst[2]==1 && stage_dst[4]==1,
              "CSR snapshot does not reflect hit/coalesced miss/fill activity");
    endtask

    logic snoop_awvalid=0, snoop_awready=1, snoop_wready=1, snoop_wvalid=1;
    wire [63:0] snoop_accepted, snoop_busy_drops, snoop_unpaired;
    logic [51:0] snoop_awaddr=0;
    logic [511:0] snoop_wdata=0;
    wire snoop_sel,snoop_invalid,packed_sel,packed_invalid;
    wire [63:0] snoop_address,snoop_drops,snoop_full,snoop_episodes,packed_address;
    wire [15:0] snoop_count,packed_count;
    logic snoop_monitor=0, packed_monitor=0;
    logic [63:0] snoop_addresses[$];
    logic [15:0] snoop_counts[$];
    logic snoop_ports[$];
    bit feature_mode;
    logic [63:0] feature_base=0, feature_row=0;
    int snoop_invalids=0,packed_valids=0;
    wppp_hint_snoop snoop (
        .feature_mode, .feature_base, .feature_row,
        .clk(clk),.rst_n(rst_n),.host_awvalid(snoop_awvalid),.host_awaddr(snoop_awaddr),
        .host_awready(snoop_awready),.host_wvalid(snoop_wvalid),.host_wready(snoop_wready),
        .host_wdata(snoop_wdata),.hint_mech_addr(64'h90000000),
        .hint_enq_sel(snoop_sel),.hint_enq_address(snoop_address),
        .hint_enq_num_of_cl(snoop_count),.hint_enq_invalid(snoop_invalid),
        .hint_line_accepted_count(snoop_accepted),.hint_line_busy_drop_count(snoop_busy_drops),
        .hint_line_unpaired_count(snoop_unpaired),
        .hint_line_drop_count(snoop_drops),.hint_line_full_cycle_count(snoop_full),
        .hint_line_full_episode_count(snoop_episodes));
    wppp_hint_snoop #(.PACKED_HINT_FORMAT(1)) packed_snoop (
        .feature_mode(1'b0), .feature_base('0), .feature_row('0),
        .clk(clk),.rst_n(rst_n),.host_awvalid(snoop_awvalid),.host_awaddr(snoop_awaddr),
        .host_awready(snoop_awready),.host_wvalid(snoop_wvalid),.host_wready(snoop_wready),
        .host_wdata(snoop_wdata),.hint_mech_addr(64'h90000000),
        .hint_enq_sel(packed_sel),.hint_enq_address(packed_address),
        .hint_enq_num_of_cl(packed_count),.hint_enq_invalid(packed_invalid),
        .hint_line_accepted_count(),.hint_line_busy_drop_count(),.hint_line_unpaired_count(),
        .hint_line_drop_count(),.hint_line_full_cycle_count(),.hint_line_full_episode_count());
    always @(posedge clk) begin
        if(snoop_monitor) begin
            if(snoop_invalid) snoop_invalids++;
            if(snoop_address!=0) begin
                snoop_addresses.push_back(snoop_address);
                snoop_counts.push_back(snoop_count);
                snoop_ports.push_back(snoop_sel);
            end
        end
        if(packed_monitor && packed_address!=0) begin
            check(!packed_invalid && packed_address==64'h20000000 && packed_count==16'd128,
                  "explicit packed compatibility decode mismatch");
            packed_valids++;
        end
    end
    task automatic snoop_write(input logic [51:0] address,input logic [511:0] data);
        @(negedge clk); snoop_awvalid=1; snoop_awaddr=address; snoop_wdata=data;
        @(negedge clk); snoop_awvalid=0;
    endtask
    task automatic feature_ids;
        logic [511:0] packet;
        logic [63:0] expected_addr[$], expected_count[$], base;
        logic expected_port[$];
        logic [31:0] fid, limit;
        int invalids, rows, packets;
        invalids=0; packets=0;
        snoop_monitor=1; feature_mode=1;
        // Issue at the earliest free edge, changing the configuration on
        // every capture. Include carries between halves of the multiplier.
        for (int p=0; p<256; p++) begin
            rows = 1+p%16;
            limit = p<16 ? 32'hffffffff : 32'hc0000000;
            base = 64'h12_0000_0040 + 64'hfffc0*p;
            feature_base=base;
            feature_row={limit,32'(rows)};
            for (int lane=0;lane<16;lane++) begin
                case (lane)
                    0: fid=1;
                    1: fid=0;
                    2: fid=32'h0000ffff;
                    3: fid=32'h00010000;
                    4: fid=32'h8000ffff;
                    5: fid=32'hffffffff;
                    6: fid=32'h11111111;
                    7: fid=32'h11111111;
                    15: fid=limit;
                    default: fid=32'h73102517*p+32'h9e3779b9*lane;
                endcase
                packet[lane*32+:32]=fid;
                if (fid>limit) invalids++;
                else if (fid!=0) begin
                    expected_addr.push_back(base + 64'(fid)*rows*64);
                    expected_count.push_back(rows);
                    expected_port.push_back(p[0]^lane[0]);
                end
            end
            snoop_awvalid=1; snoop_awaddr=52'h90000fc0; snoop_wdata=packet;
            cycles(1); packets++;
            feature_base='1; feature_row=0; snoop_wdata='0;
            snoop_awvalid=0;
            cycles(15);
            snoop_awvalid=1; // accepted on the last occupied edge, always dropped
            cycles(1);
            snoop_awvalid=0;
        end
        cycles(6);
        check(snoop_addresses.size()==expected_addr.size() && snoop_invalids==invalids,
              "ID16 accepted/invalid feature totals");
        foreach (expected_addr[i]) begin
            check(snoop_addresses[i]===expected_addr[i] && snoop_counts[i]===expected_count[i] &&
                  snoop_ports[i]===expected_port[i], "ID16 address, row length or engine");
        end
        check(snoop_full==16*packets && snoop_accepted==2*packets &&
              snoop_episodes==packets && snoop_busy_drops==packets,
              "ID16 busy accounting or packet spacing");
        // Bad configuration rejects only nonzero slots. Zero leaves a hole.
        for (int c=0;c<9;c++) begin
            feature_base=64'h10000000; feature_row={32'd1,32'd4};
            case (c)
                0: feature_base=0;
                1: feature_base[0]=1;
                2: feature_base[48]=1;
                3: feature_row[31:0]=0;
                4: feature_row[31:0]=17;
                5: feature_row[31:0]=33;
                6: feature_row[31]=1;
                7: feature_row[63:32]=0;
                8: feature_base=64'h0000_ffff_ffff_ff00;
            endcase
            snoop_write(52'h90000000, {32'd1,448'b0,32'd1});
            cycles(22);
            invalids+=2;
            check(snoop_addresses.size()==expected_addr.size() && snoop_invalids==invalids,
                  "ID16 bad table configuration, ID bound, padding or VA overflow");
        end
        // Switch formats with an ID still in flight. A direct hint cannot
        // overtake the pending last row, even if software changes mode early.
        feature_base=64'h20000000; feature_row={32'd10,32'd3};
        snoop_write(52'h90000000, {32'd10,480'b0});
        cycles(16); feature_mode=0;
        packet={448'b0,48'h10000000,16'd9};
        snoop_write(52'h90000000,packet);
        cycles(5);
        snoop_write(52'h90000000,packet);
        cycles(12);
        check(snoop_busy_drops==packets+1 && snoop_addresses.size()==expected_addr.size()+2 &&
              snoop_addresses[$-1]==64'h20000780 && snoop_counts[$-1]==3 &&
              snoop_addresses[$]==64'h10000000 && snoop_counts[$]==9,
              "ID16 return to VA/count mode");
        // Clear a packet between its first lane and arithmetic writeback.
        feature_mode=1;
        snoop_write(52'h90000000, {16{32'd1}});
        cycles(3); rst_n=0; cycles(3); rst_n=1; cycles(24);
        check(snoop_accepted==0 && snoop_full==0 && snoop_invalids==invalids &&
              snoop_addresses.size()==expected_addr.size()+2, "ID16 stale hint after reset");
        $display("FID1 rows=%0d invalid=%0d packets=%0d",expected_addr.size(),invalids,packets);
    endtask

    // Drive one complete, single-beat transaction while the bridge stalls.
    // Compare with an independent one-line buffer draining eight slots.
    task automatic hint_accept;
        logic [63:0] expected[$];
        logic [63:0] offered, captured, busy, busy_cycles, invalid_pairs;
        int occupied, stalls, gap, tag;
        bit paired, in_page;
        offered=0; captured=0; busy=0; busy_cycles=0; invalid_pairs=0;
        occupied=0; snoop_monitor=1;
        for (int k=0;k<400;k++) begin
            // The first 37 cases sweep 0..36 stalls from empty. The next
            // two replay the exact same payload after the buffer drains.
            gap=(k<39) ? 9 : ((k*11)%13);
            stalls=(k<37) ? k : (k<50 ? 0 : ((k*7)%23));
            if (k==399) stalls=1024;
            if (k==39 || k==40) gap=0;
            in_page=(k%17!=0 || k<50);
            paired=(k%19!=0 || k<50);
            tag=k==38 ? 37 : k;
            cycles(gap);
            occupied=(occupied>gap) ? occupied-gap : 0;
            snoop_awaddr=in_page ? 52'h90000fc0 : 52'h90001000;
            for (int lane=0;lane<8;lane++)
                snoop_wdata[64*lane+:64]={16'h1234,16'(tag),16'(lane*2048),16'd17};
            snoop_awvalid=1; snoop_wvalid=paired || k[0]; snoop_awready=0; snoop_wready=0;
            if(in_page) busy_cycles+=(stalls<occupied) ? stalls : occupied;
            occupied=(occupied>stalls) ? occupied-stalls : 0;
            cycles(stalls);
            check(snoop_accepted===offered && snoop_episodes===captured &&
                  snoop_busy_drops===busy,"attempt counted before acceptance");
            snoop_awready=1; snoop_wready=paired || !k[0];
            if(in_page && occupied!=0) busy_cycles++;
            if(in_page && !paired) invalid_pairs++;
            if(in_page && paired) begin
                offered++;
                if(occupied!=0) busy++;
                else begin
                    captured++;
                    occupied=9;
                    for (int lane=0;lane<8;lane++)
                        expected.push_back({16'b0,snoop_wdata[64*lane+16+:48]});
                end
            end
            cycles(1);
            snoop_awvalid=0; snoop_wvalid=0;
            if(occupied!=0) occupied--;
            check(snoop_accepted===offered && snoop_busy_drops===busy &&
                  snoop_drops===busy_cycles && snoop_episodes===captured &&
                  snoop_unpaired===invalid_pairs,"accepted/drop/observation accounting");
        end
        cycles(10);
        check(snoop_invalids==0 && snoop_full==8*captured && snoop_accepted==snoop_episodes+snoop_busy_drops &&
              busy>0 && invalid_pairs>0 && expected.size()==snoop_addresses.size(),"packet conservation");
        foreach(expected[i])
            check(snoop_addresses[i]===expected[i] && snoop_counts[i]===17,"lost, reordered or duplicated hint lane");
        $display("HINT_ACCOUNTING packets=%0d captures=%0d busy_drops=%0d observations=%0d lanes=%0d",
                 offered,captured,busy,busy_cycles,expected.size());
        // Reset during serialization, then present a new packet.
        snoop_awvalid=1; snoop_wvalid=1; snoop_wready=1; snoop_awaddr=52'h90000000;
        cycles(1); snoop_awvalid=0; cycles(3); rst_n=0; cycles(2);
        check({snoop_address,snoop_accepted,snoop_busy_drops,snoop_episodes,
               snoop_unpaired,snoop_drops,snoop_full}==='0,"snoop reset state");
        rst_n=1; cycles(10);
        check(snoop_full==0,"residual data after reset");
        snoop_write(52'h90000000,snoop_wdata); cycles(10);
        check(snoop_accepted==1 && snoop_episodes==1 && snoop_full==8,"first packet after reset");
    endtask
    task automatic hint_abi;
        logic [511:0] line_data;
        snoop_monitor=1; line_data='0;
        line_data[0+:64]={48'h000020000040,16'd1};
        line_data[64+:64]={48'b0,16'hffff}; // Zero VA is unused regardless of count.
        line_data[128+:64]={48'h000020000001,16'd1};
        line_data[192+:64]={48'h000020000000,16'd0};
        line_data[256+:64]={48'h800020000000,16'hffff};
        line_data[320+:64]={48'hffff00000000,16'd3};
        snoop_write(52'h90000480,line_data);
        snoop_write(52'h900004c0,line_data); // busy line is dropped atomically
        cycles(12);
        check(snoop_addresses.size()==3 && snoop_invalids==2,"paper ABI valid/unused/invalid classification wrong");
        check(snoop_addresses[0]==64'h20000040 && snoop_counts[0]==1 &&
              snoop_addresses[1]==64'h0000800020000000 && snoop_counts[1]==65535 &&
              snoop_addresses[2]==64'h0000ffff00000000 && snoop_counts[2]==3,
              "paper ABI address/count bits decoded incorrectly");
        check(snoop_drops==1 && snoop_full==8 && snoop_episodes==1,"snoop line pressure accounting wrong");
        snoop_write(52'h90001000,line_data); cycles(12);
        check(snoop_addresses.size()==3,"write outside configured 4 KiB hint page was captured");
        snoop_monitor=0; packed_monitor=1; line_data='0;
        line_data[0+:64]={6'b0,16'd128,42'h800000};
        snoop_write(52'h90000000,line_data); cycles(12);
        check(packed_valids==1,"packed compatibility did not decode exactly one hint");
    endtask
    initial begin
        if($test$plusargs("RUN_ATC_CAPACITY")) test_name="RUN_ATC_CAPACITY";
        else if($test$plusargs("RUN_ATC_VECTOR_SPLITS")) test_name="RUN_ATC_VECTOR_SPLITS";
        else if($test$plusargs("RUN_ATC_PAGES")) test_name="RUN_ATC_PAGES";
        else if($test$plusargs("RUN_ATC_MAX_HINT")) test_name="RUN_ATC_MAX_HINT";
        else if($test$plusargs("RUN_ATC_MSHR")) test_name="RUN_ATC_MSHR";
        else if($test$plusargs("RUN_ATC_MIN_LATENCY")) test_name="RUN_ATC_MIN_LATENCY";
        else if($test$plusargs("RUN_ATC_REPLACEMENT")) test_name="RUN_ATC_REPLACEMENT";
        else if($test$plusargs("RUN_ATC_RANGE")) test_name="RUN_ATC_RANGE";
        else if($test$plusargs("RUN_ATC_FLUSH")) test_name="RUN_ATC_FLUSH";
        else if($test$plusargs("RUN_ATC_FILL_PHASES")) test_name="RUN_ATC_FILL_PHASES";
        else if($test$plusargs("RUN_ATC_HIT_LATENCY")) test_name="RUN_ATC_HIT_LATENCY";
        else if($test$plusargs("RUN_ATC_READY_RACE")) test_name="RUN_ATC_READY_RACE";
        else if($test$plusargs("RUN_ATC_PRESSURE")) test_name="RUN_ATC_PRESSURE";
        else if($test$plusargs("RUN_ATC_STATS_CDC")) test_name="RUN_ATC_STATS_CDC";
        else if($test$plusargs("RUN_ATC_FEATURE_IDS")) test_name="RUN_ATC_FEATURE_IDS";
        else if($test$plusargs("RUN_ATC_HINT_ACCEPT")) test_name="RUN_ATC_HINT_ACCEPT";
        else if($test$plusargs("RUN_ATC_HINT_ABI")) test_name="RUN_ATC_HINT_ABI";
        else test_name="RUN_ATC_TIMER_REUSE";
        initialize();
        case(test_name)
            "RUN_ATC_CAPACITY":capacity();
            "RUN_ATC_VECTOR_SPLITS":vector_splits();
            "RUN_ATC_PAGES":pages(); "RUN_ATC_MAX_HINT":max_hint();
            "RUN_ATC_HIT_LATENCY":hit_latency();
            "RUN_ATC_MIN_LATENCY":minimum_latency();
            "RUN_ATC_MSHR":mshr(); "RUN_ATC_REPLACEMENT":replacement();
            "RUN_ATC_RANGE":range_checks(); "RUN_ATC_FLUSH":flush_checks();
            "RUN_ATC_FILL_PHASES":fill_phases(); "RUN_ATC_READY_RACE":ready_race(); "RUN_ATC_PRESSURE":pressure(); "RUN_ATC_STATS_CDC":stats_cdc_checks();
            "RUN_ATC_FEATURE_IDS":feature_ids();
            "RUN_ATC_HINT_ACCEPT":hint_accept();
            "RUN_ATC_HINT_ABI":hint_abi(); default:timer_reuse();
        endcase
        $display("WPPP_TEST_PASS: %s",test_name);
        $finish;
    end
    initial begin #10000000; $fatal(1,"WPPP_TEST_FAIL: watchdog"); end
endmodule

module wppp_atc_min_latency_tb;
    wppp_atc_directed_tb #(.TEST_LATENCY(1)) tb();
endmodule

// Exercise one lookup per edge directly at the four-bank cache, independently
// of the translator FSM's single-fragment issue rate.
module wppp_atc_bank_stream_tb;
    localparam int RESPONSE_EDGE = wppp_atc_config::WARM_HIT_CYCLES - 2;
    logic clk = 0, rst_n = 0, lookup_valid = 0, insert_valid = 0;
    logic [35:0] lookup_vpn = 0, insert_vpn = 0;
    logic [39:0] insert_ppn = 0, lookup_rsp_ppn;
    logic lookup_ready, lookup_rsp_valid, lookup_rsp_hit, insert_ready, insert_commit;
    logic flush_busy, flush_done;
    logic expected_hit;
    logic [39:0] expected_ppn;
    int tick = 0, responses = 0, commits = 0;
    typedef struct packed { int due; logic hit; logic [39:0] ppn; } response_t;
    response_t pending[$];

    always #1.25 clk = ~clk;
    wppp_translation_cache dut (.flush_req(1'b0), .*);
    always @(posedge clk) begin
        response_t item;
        tick++;
        if (rst_n) begin
            if (insert_commit) commits++;
            if (lookup_valid) begin
                if (!lookup_ready) $fatal(1,"unexpected lookup stall");
                item = '{tick + RESPONSE_EDGE, expected_hit, expected_ppn};
                pending.push_back(item);
            end
            if (pending.size() && pending[0].due == tick) begin
                item = pending.pop_front();
                if (lookup_rsp_valid !== 1'b1 || lookup_rsp_hit !== item.hit ||
                    (item.hit && lookup_rsp_ppn !== item.ppn))
                    $fatal(1,"wrong bank response at edge %0d, expected %h, observed %h", tick, item, lookup_rsp_ppn);
                responses++;
            end else if (lookup_rsp_valid !== 1'b0)
                $fatal(1,"unexpected bank response at edge %0d", tick);
        end
    end

    task automatic fill(input int tag, input logic [1:0] bank, input int ppn, input int set_idx=0);
        @(negedge clk);
        insert_valid = 1;
        insert_vpn = (36'(tag) << 16) | (36'(set_idx) << 2) | 36'(bank);
        insert_ppn = 40'(ppn);
    endtask
    task automatic lookup(input int tag, input logic [1:0] bank, input bit hit, input int ppn, input int set_idx=0);
        @(negedge clk);
        lookup_valid = 1;
        lookup_vpn = (36'(tag) << 16) | (36'(set_idx) << 2) | 36'(bank);
        expected_hit = hit;
        expected_ppn = 40'(ppn);
    endtask
    initial begin
        repeat (4) @(negedge clk);
        rst_n = 1;
        wait (!flush_busy);
        for (int i = 0; i < 9; i++) fill(i, 0, 100+i);
        // Duplicate tag in ways 0 and 7. The upper way has priority.
        for (int i = 0; i < 8; i++) fill(i == 7 ? 0 : i, 1, 200+i);
        @(negedge clk);
        insert_valid = 0;
        repeat (2) @(negedge clk);
        lookup(0, 0, 0, 0);
        lookup(0, 1, 1, 207);
        for (int i = 1; i < 7; i++) begin
            lookup(i, 0, 1, 100+i);
            lookup(i, 1, 1, 200+i);
        end
        @(negedge clk); lookup_valid = 0;
        lookup(8, 0, 1, 108);
        lookup(7, 1, 0, 0);
        @(negedge clk); lookup_valid = 0;
        repeat (RESPONSE_EDGE+2) @(negedge clk);
        // Alternate two sets within one bank. Each must wrap independently,
        // including the read immediately following a write to the other set.
        for (int tag = 0; tag < 9; tag++) begin
            fill(tag, 0, 300+tag, 1);
            fill(tag, 0, 400+tag, 2);
        end
        @(negedge clk); insert_valid = 0;
        repeat (2) @(negedge clk);
        for (int tag = 0; tag < 9; tag++) begin
            lookup(tag, 0, tag != 0, 300+tag, 1);
            lookup(tag, 0, tag != 0, 400+tag, 2);
        end
        @(negedge clk); lookup_valid = 0;
        repeat (RESPONSE_EDGE+2) @(negedge clk);
        if (responses != 34 || commits != 35 || pending.size())
            $fatal(1,"expected 34 responses and 35 commits, got %0d and %0d", responses, commits);
        // Identical tag and row, unique data. Keep all four bank responses
        // in flight and include high tag bits plus the first and last rows.
        for(int bank=0;bank<4;bank++) begin
            fill(20'h80000,bank[1:0],600+bank,0);
            fill(20'hfffff,bank[1:0],700+bank,16383);
        end
        @(negedge clk); insert_valid=0;
        repeat(3) @(negedge clk);
        for (int i=0; i<128; i++) begin
            if (i[2]) lookup(20'hfffff,i[1:0],1,700+(i%4),16383);
            else lookup(20'h80000,i[1:0],1,600+(i%4),0);
            if (i%11 == 7) begin @(negedge clk); lookup_valid=0; end
        end
        @(negedge clk); lookup_valid=0;
        repeat (RESPONSE_EDGE+2) @(negedge clk);
        if (responses!=162 || commits!=43 || pending.size()) $fatal(1,"four-bank traffic incomplete");
        // A read of a different bank in the same row may proceed on
        // both insert edges. The writing bank must stall for both.
        for(int b=0;b<4;b++) begin
            fill(40+b,b[1:0],900+b,3);
            lookup_vpn=(36'(40+b)<<16) | 36'(12+b);
            #0.1; if (lookup_ready!==0) $fatal(1,"overlooked incoming collision");
            lookup_vpn[1:0]=2'(b+1);
            #0.1; if (lookup_ready!==1) $fatal(1,"false cross-bank conflict");
            @(negedge clk); insert_valid=0;
            lookup_vpn[1:0]=b[1:0];
            #0.1; if (lookup_ready!==0) $fatal(1,"overlooked commit collision");
            lookup_vpn[1:0]=2'(b+1);
            #0.1; if (lookup_ready!==1) $fatal(1,"false cross-bank commit conflict");
            lookup(40+b,b[1:0],1,900+b,3);
            @(negedge clk); lookup_valid=0;
        end
        repeat (RESPONSE_EDGE+2) @(negedge clk);
        if (responses!=166 || commits!=47 || pending.size()) $fatal(1,"collision replay incomplete");
        $display("WPPP_TEST_PASS: RUN_ATC_BANK_STREAM");
        $finish;
    end
    initial begin #1000000; $fatal(1,"bank stream watchdog"); end
endmodule
