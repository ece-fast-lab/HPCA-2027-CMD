module wppp_translation_stage #(
    parameter bit LEGACY_DIRECT_MODE = 1'b0,
    parameter int CACHE_BANKS = wppp_atc_config::BANKS,
    parameter int CACHE_SETS = wppp_atc_config::SETS,
    parameter int CACHE_WAYS = wppp_atc_config::WAYS,
    // At 400 MHz, 440 cycles emulate a 1.1 us translation service. The
    // generated cache RAM commits the returned mapping one cycle later.
    parameter int TRANSLATION_LATENCY = 440,
    parameter int HINT_FIFO_DEPTH = 32,
    parameter int MSHR_SETS = 32,
    parameter int MSHR_WAYS = 8,
    parameter int STATS_COUNT = 17,
    parameter int MAX_HINT_CACHELINES = 65535
) (
    input  logic        clk,
    input  logic        rst_n,

    input  logic        hint_valid_i,
    input  logic        hint_invalid_i,
    input  logic        hint_sel_i,
    input  logic [63:0] hint_address_i,
    input  logic [15:0] hint_count_i,

    input  logic [63:0] translation_offset_i,
    input  logic [63:0] pa_range_start_i,
    input  logic [63:0] pa_range_span_i,
    input  logic        flush_req_i,
    input  logic        engine0_ready_i,
    input  logic        engine1_ready_i,

    output logic        hint_valid_o,
    output logic        hint_sel_o,
    output logic [63:0] hint_address_o,
    output logic [15:0] hint_count_o,

    output logic        flush_busy_o,
    output logic [63:0] status_o,
    output logic [63:0] stats_o [0:STATS_COUNT-1]
);
    generate
        if (LEGACY_DIRECT_MODE) begin : LEGACY_DIRECT
            // This branch is intentionally transparent and contains no cache.
            // It exists only to preserve the established direct-PA regression.
            always_comb begin
                hint_valid_o = hint_valid_i && (hint_address_i != 0);
                hint_sel_o = hint_sel_i;
                hint_address_o = hint_address_i;
                hint_count_o = hint_count_i;
                flush_busy_o = 1'b0;
                status_o = 64'h1;
                for (int stat = 0; stat < STATS_COUNT; stat++) begin
                    stats_o[stat] = '0;
                end
            end
        end else begin : TRANSLATED
            localparam int VPN_WIDTH = 36;
            localparam int PPN_WIDTH = 40;
            localparam int MSHR_SET_W = $clog2(MSHR_SETS);
            localparam int MSHR_WAY_W = $clog2(MSHR_WAYS);
            localparam int MSHR_COUNT_W = $clog2(MSHR_SETS * MSHR_WAYS + 1);
            localparam int TIMER_PTR_W =
                (TRANSLATION_LATENCY > 1) ? $clog2(TRANSLATION_LATENCY) : 1;
            localparam int AUX_FLUSH_ENTRIES =
                (TRANSLATION_LATENCY > MSHR_SETS * MSHR_WAYS) ?
                    TRANSLATION_LATENCY : MSHR_SETS * MSHR_WAYS;
            localparam int AUX_FLUSH_W =
                (AUX_FLUSH_ENTRIES > 1) ? $clog2(AUX_FLUSH_ENTRIES) : 1;

            typedef enum logic [2:0] {
                HINT_IDLE,
                HINT_LOOKUP_REQ,
                HINT_LOOKUP_WAIT,
                HINT_CHECK_RANGE,
                HINT_EMIT,
                HINT_MISS_RESERVE
            } hint_state_t;

            logic [80:0] hint_fifo_data;
            logic [80:0] hint_fifo_q;
            logic [4:0] hint_fifo_usedw;
            logic [5:0] hint_fifo_occupancy;
            logic hint_fifo_full;
            logic hint_fifo_empty;
            logic hint_fifo_sclr;
            logic hint_fifo_full_d;
            logic hint_format_invalid;
            logic [64:0] hint_va_end;
            logic hint_push_req;
            logic hint_push;
            logic hint_pop;

            hint_state_t hint_state;
            logic current_sel;
            logic [63:0] current_va;
            logic [15:0] current_count;
            logic [6:0] lines_to_page_end;
            logic [6:0] lookup_lines;
            logic [VPN_WIDTH-1:0] fragment_vpn;
            logic [VPN_WIDTH-1:0] next_page;
            logic [15:0] remaining_lines;
            logic [5:0] last_line_in_page;
            logic [63:0] emit_address;
            logic [15:0] emit_count;
            logic emit_engine_ready;

            logic cache_lookup_valid;
            logic cache_lookup_ready;
            logic cache_rsp_valid;
            logic cache_rsp_hit;
            logic [PPN_WIDTH-1:0] cache_rsp_ppn;
            logic cache_insert_valid;
            logic cache_insert_ready;
            logic cache_insert_commit;
            logic [VPN_WIDTH-1:0] cache_insert_vpn;
            logic [PPN_WIDTH-1:0] cache_insert_ppn;
            logic cache_flush_busy;
            logic cache_flush_done;
            logic flush_complete;

            logic [MSHR_SETS-1:0][MSHR_WAYS-1:0] mshr_valid;
            logic [VPN_WIDTH-1:0]
                mshr_vpn [MSHR_SETS][MSHR_WAYS];
            logic [MSHR_SET_W-1:0] mshr_lookup_set;
            logic [VPN_WIDTH-1:0] mshr_row_vpn [MSHR_WAYS];
            logic [MSHR_WAYS-1:0] mshr_tag_match;
            logic [MSHR_WAYS-1:0] mshr_match_vec;
            logic [MSHR_WAYS-1:0] mshr_free_vec;
            logic mshr_match;
            logic mshr_free;
            logic [MSHR_WAY_W-1:0] mshr_free_way;
            logic [MSHR_SETS-1:0] reserve_set_mask;
            logic [MSHR_WAYS-1:0] reserve_way_mask;
            logic [MSHR_COUNT_W-1:0] mshr_occupancy;
            logic [MSHR_COUNT_W-1:0] mshr_highwater;
            logic lookup_saw_matching_fill;

            logic timer_valid [TRANSLATION_LATENCY];
            typedef struct packed {
                logic [MSHR_SET_W-1:0] set_index;
                logic [MSHR_WAY_W-1:0] way;
                logic [VPN_WIDTH-1:0] vpn;
                logic [PPN_WIDTH-1:0] ppn;
            } fill_record_t;
            fill_record_t allocation_record, due_fill;
            logic timer_write;
            logic [TIMER_PTR_W-1:0] timer_ptr;
            logic [TIMER_PTR_W-1:0] timer_next_ptr;
            logic timer_due_valid;
            logic timer_slot_available;
            logic timer_full_d;

            logic miss_event;
            logic mshr_release_event;
            logic mshr_allocate_event;
            logic coalesce_event;
            logic mshr_drop_event;
            logic timer_drop_event;
            logic [51:0] translated_page_base;
            logic [51:0] translated_pa;
            logic translation_subtract_valid;
            logic [51:0] translated_last_byte;
            logic [63:0] configured_pa_start;
            logic [64:0] configured_pa_end;
            logic configured_span_nonzero;
            logic hit_above_lower_bound;
            logic hit_below_upper_bound;

            logic [AUX_FLUSH_W-1:0] aux_flush_index;

            logic [63:0] hit_count;
            logic [63:0] miss_count;
            logic [63:0] coalesced_miss_count;
            logic [63:0] unique_miss_count;
            logic [63:0] insertion_count;
            logic [63:0] pa_reject_count;
            logic [63:0] invalid_hint_count;
            logic [63:0] hint_fifo_drop_count;
            logic [63:0] mshr_admission_drop_count;
            logic [63:0] timer_drop_count;
            logic [63:0] flush_hint_drop_count;
            logic [5:0] flush_drop_delta;
            logic flush_input_drop;
            logic [63:0] mshr_flush_cancel_count;
            logic [63:0] hint_fifo_full_cycle_count;
            logic [63:0] timer_full_cycle_count;
            logic [63:0] hint_fifo_full_episode_count;
            logic [63:0] timer_full_episode_count;

            function automatic logic [MSHR_SET_W-1:0] mshr_hash(
                input logic [VPN_WIDTH-1:0] vpn
            );
                logic [MSHR_SET_W-1:0] hash;
                hash = '0;
                for (int bit_idx = 0; bit_idx < VPN_WIDTH; bit_idx++) begin
                    hash[bit_idx % MSHR_SET_W] =
                        hash[bit_idx % MSHR_SET_W] ^ vpn[bit_idx];
                end
                return hash;
            endfunction

            assign hint_fifo_data = {
                hint_sel_i, hint_address_i, hint_count_i
            };
            assign hint_fifo_occupancy = hint_fifo_full ?
                6'(HINT_FIFO_DEPTH) : {1'b0, hint_fifo_usedw};
            assign hint_fifo_sclr = !rst_n || cache_flush_busy || flush_req_i;
            assign hint_va_end = {1'b0, hint_address_i} +
                ({49'b0, hint_count_i} << 6);
            assign hint_format_invalid = hint_invalid_i ||
                (hint_valid_i &&
                 ((hint_address_i == 0) ||
                  (hint_address_i[63:48] != 0) ||
                  (hint_address_i[5:0] != 0) ||
                  (hint_count_i == 0) ||
                  (hint_count_i > 16'(MAX_HINT_CACHELINES)) ||
                  (hint_va_end > (65'd1 << 48))));
            assign hint_push_req = hint_valid_i && (hint_count_i != 0);
            assign hint_pop = (hint_state == HINT_IDLE) &&
                !hint_fifo_empty && !cache_flush_busy && !flush_req_i;
            assign hint_push = hint_push_req && !hint_format_invalid &&
                !cache_flush_busy && !flush_req_i &&
                !hint_fifo_full;

            // The IP is registered show-ahead: q is valid whenever empty is
            // low.  Its default full behavior rejects a write even when a
            // simultaneous read occurs, matching the specified drop-on-full
            // policy and its CSR accounting.
            fifo_81b_32d hint_fifo (
                .data(hint_fifo_data),
                .wrreq(hint_push),
                .rdreq(hint_pop),
                .clock(clk),
                .sclr(hint_fifo_sclr),
                .q(hint_fifo_q),
                .usedw(hint_fifo_usedw),
                .full(hint_fifo_full),
                .empty(hint_fifo_empty)
            );

            assign lines_to_page_end = 7'd64 - {1'b0, current_va[11:6]};
            assign fragment_vpn = current_va[47:12];
            assign emit_engine_ready = current_sel ?
                engine1_ready_i : engine0_ready_i;

            // This interface is an enqueue strobe, sampled by the selected
            // engine on this same edge. Registering the strobe from last
            // cycle's READY can lose a fragment when software disables the
            // engine before its FIFO actually samples the enqueue.
            assign hint_valid_o = (hint_state == HINT_EMIT) &&
                emit_engine_ready && rst_n && !cache_flush_busy && !flush_req_i;
            assign hint_sel_o = current_sel;
            assign hint_address_o = emit_address;
            assign hint_count_o = emit_count;

            assign cache_lookup_valid = hint_state == HINT_LOOKUP_REQ;
            assign miss_event = (hint_state == HINT_LOOKUP_WAIT) &&
                cache_rsp_valid && !cache_rsp_hit;
            // N: start page-split, address-window and MSHR work in parallel
            // with the RAM lookup. Configuration is stable during service.
            always_ff @(posedge clk) begin
                if (cache_lookup_valid && cache_lookup_ready) begin
                    lookup_lines <= (current_count <= {9'b0, lines_to_page_end}) ?
                        current_count[6:0] : lines_to_page_end;
                    // A continuation always starts at the next page boundary.
                    next_page <= fragment_vpn + 1'b1;
                    mshr_lookup_set <= mshr_hash(fragment_vpn);
                    translation_subtract_valid <= (translation_offset_i[63:52] == 0) &&
                        (translation_offset_i[11:0] == 0) &&
                        ({4'b0, fragment_vpn} >= translation_offset_i[51:12]);
                    translated_page_base <= {4'b0, fragment_vpn, 12'b0} -
                                            translation_offset_i[51:0];
                    configured_pa_start <= pa_range_start_i;
                    configured_pa_end <= {1'b0, pa_range_start_i} + {1'b0, pa_range_span_i};
                    configured_span_nonzero <= (pa_range_span_i != 0);
                end
                if (hint_state == HINT_LOOKUP_WAIT) begin
                    // A fragment spans 1..64 lines and never crosses a page.
                    // Its inclusive last line always fits in six bits.
                    last_line_in_page <= current_va[11:6] + lookup_lines[5:0] - 6'd1;
                    remaining_lines <= current_count - {9'b0, lookup_lines};
                    for (int way = 0; way < MSHR_WAYS; way++) begin
                        mshr_row_vpn[way] <= mshr_vpn[mshr_lookup_set][way];
                        mshr_tag_match[way] <= mshr_row_vpn[way] == fragment_vpn;
                    end
                end
            end

            always_comb begin
                // This single-lookup FSM cannot allocate another VPN during
                // the read. Fills can retire a way, so use live valid bits
                // for both match and free selection at miss classification.
                mshr_match_vec = mshr_tag_match & mshr_valid[mshr_lookup_set];
                mshr_free_vec = ~mshr_valid[mshr_lookup_set];
                mshr_free_way = '0;
                for (int way = 0; way < MSHR_WAYS; way++) begin
                    if (mshr_free_vec[way]) begin
                        mshr_free_way = MSHR_WAY_W'(way);
                    end
                end
            end

            assign mshr_match = |mshr_match_vec;
            assign mshr_free = |mshr_free_vec;

            // Capture the slot and its mapping on the response edge, before
            // the fragment cursor advances. No other lookup can reserve a way
            // before this candidate commits. A fill may retire a different way.
            always_ff @(posedge clk) begin
                if (hint_state == HINT_LOOKUP_WAIT) begin
                    reserve_set_mask <= MSHR_SETS'(1) << mshr_lookup_set;
                    allocation_record <= '{set_index: mshr_lookup_set, way: mshr_free_way,
                                           vpn: fragment_vpn, ppn: translated_page_base[51:12]};
                end
            end
            for (genvar w = 0; w < MSHR_WAYS; w++) begin : RESERVE_WAY
                // Match the highest-free-way priority of the encoded timer ID.
                always_ff @(posedge clk) begin
                    if (hint_state == HINT_LOOKUP_WAIT)
                        reserve_way_mask[w] <= mshr_free_vec[w] && !(|(mshr_free_vec >> (w + 1)));
                end
            end
            for (genvar s = 0; s < MSHR_SETS; s++) begin : MSHR_SET
                for (genvar w = 0; w < MSHR_WAYS; w++) begin : MSHR_WAY
                    wire reserve_here = mshr_allocate_event && reserve_set_mask[s] && reserve_way_mask[w];
                    wire retire_here = mshr_release_event &&
                        due_fill.set_index == MSHR_SET_W'(s) && due_fill.way == MSHR_WAY_W'(w);
                    always_ff @(posedge clk) begin
                        if (reserve_here)
                            mshr_vpn[s][w] <= allocation_record.vpn;
                        if (!rst_n)
                            mshr_valid[s][w] <= 1'b0;
                        else if (cache_flush_busy || flush_req_i) begin
                            if (aux_flush_index == AUX_FLUSH_W'(s * MSHR_WAYS + w))
                                mshr_valid[s][w] <= 1'b0;
                        end else if (retire_here)
                            mshr_valid[s][w] <= 1'b0;
                        else if (reserve_here)
                            mshr_valid[s][w] <= 1'b1;
                    end
                end
            end

            // Timer and live miss-table slot commit together. Prefetch the next
            // timer slot one edge before expiry to retain allocation + latency.
            assign timer_write = mshr_allocate_event;
            assign timer_next_ptr = (timer_ptr == TIMER_PTR_W'(TRANSLATION_LATENCY - 1)) ?
                '0 : timer_ptr + 1'b1;
            if (TRANSLATION_LATENCY == 1) begin : SINGLE_SLOT
                // The newly allocated record is the next due record.
                always_ff @(posedge clk) begin
                    if (timer_write) due_fill <= allocation_record;
                end
            end else begin : TIMER_RAM
                // The current write slot and next read slot are distinct,
                // including at wraparound. Validity is cleared separately.
                wppp_atc_sdp_ram #(
                    .WIDTH($bits(fill_record_t)), .DEPTH(TRANSLATION_LATENCY)
                ) records (
                    .clk(clk), .write_enable(timer_write), .write_address(timer_ptr),
                    .write_data(allocation_record), .read_address(timer_next_ptr),
                    .read_data(due_fill)
                );
            end
            assign timer_due_valid = timer_valid[timer_ptr] && rst_n &&
                !cache_flush_busy && !flush_req_i;
            assign cache_insert_valid = timer_due_valid;
            assign cache_insert_vpn = due_fill.vpn;
            assign cache_insert_ppn = due_fill.ppn;
            assign mshr_release_event =
                timer_due_valid && cache_insert_ready;
            assign timer_slot_available =
                !timer_valid[timer_ptr] || mshr_release_event;
            assign coalesce_event = miss_event &&
                translation_subtract_valid && (mshr_match || lookup_saw_matching_fill);
            assign mshr_allocate_event = (hint_state == HINT_MISS_RESERVE) &&
                rst_n && !cache_flush_busy && !flush_req_i && timer_slot_available;
            assign mshr_drop_event =
                miss_event && translation_subtract_valid &&
                !mshr_match && !lookup_saw_matching_fill && !mshr_free;
            // The wheel has one slot per service cycle.  A collision means
            // finite timer capacity was exhausted; the miss is counted and
            // discarded without allocating an unreachable MSHR entry.
            assign timer_drop_event = (hint_state == HINT_MISS_RESERVE) &&
                !timer_slot_available;

            assign translated_pa = {cache_rsp_ppn, current_va[11:0]};
            assign translated_last_byte = {cache_rsp_ppn, last_line_in_page, 6'h3f};

            wppp_translation_cache #(
                .BANKS(CACHE_BANKS),
                .SETS(CACHE_SETS),
                .WAYS(CACHE_WAYS),
                .VPN_WIDTH(VPN_WIDTH),
                .PPN_WIDTH(PPN_WIDTH)
            ) cache_inst (
                .clk(clk),
                .rst_n(rst_n),
                .lookup_valid(cache_lookup_valid),
                .lookup_vpn(fragment_vpn),
                .lookup_ready(cache_lookup_ready),
                .lookup_rsp_valid(cache_rsp_valid),
                .lookup_rsp_hit(cache_rsp_hit),
                .lookup_rsp_ppn(cache_rsp_ppn),
                .insert_valid(cache_insert_valid),
                .insert_vpn(cache_insert_vpn),
                .insert_ppn(cache_insert_ppn),
                .insert_ready(cache_insert_ready),
                .insert_commit(cache_insert_commit),
                .flush_req(flush_req_i),
                .flush_busy(cache_flush_busy),
                .flush_done(cache_flush_done)
            );

            assign flush_busy_o = cache_flush_busy;

            always_comb begin
                status_o = '0;
                status_o[0] = !cache_flush_busy;
                status_o[1] = cache_flush_busy;
                status_o[2] = flush_complete;
                status_o[16:8] = 9'(mshr_occupancy);
                status_o[32:24] = 9'(mshr_highwater);

                stats_o[0] = hit_count;
                stats_o[1] = miss_count;
                stats_o[2] = coalesced_miss_count;
                stats_o[3] = unique_miss_count;
                stats_o[4] = insertion_count;
                stats_o[5] = pa_reject_count;
                stats_o[6] = invalid_hint_count;
                stats_o[7] = hint_fifo_drop_count;
                stats_o[8] = mshr_admission_drop_count;
                stats_o[9] = timer_drop_count;
                stats_o[10] = flush_hint_drop_count;
                stats_o[11] = mshr_flush_cancel_count;
                stats_o[12] = hint_fifo_full_cycle_count;
                stats_o[13] = timer_full_cycle_count;
                stats_o[14] = hint_fifo_full_episode_count;
                stats_o[15] = timer_full_episode_count;
                stats_o[16] = {
                    23'b0, mshr_highwater, 23'b0, mshr_occupancy
                };
            end

            // Sample losses before the FIFO is cleared. The largest delta
            // is 32 queued hints, one active hint and one incoming hint.
            assign flush_input_drop = (flush_req_i || cache_flush_busy) &&
                hint_push_req && !hint_format_invalid;
            always_ff @(posedge clk) begin
                if (!rst_n) begin
                    flush_drop_delta <= '0;
                    flush_hint_drop_count <= '0;
                end else begin
                    if (flush_req_i && !cache_flush_busy)
                        flush_drop_delta <= hint_fifo_occupancy +
                            6'(hint_state != HINT_IDLE) + 6'(flush_input_drop);
                    else
                        flush_drop_delta <= 6'(flush_input_drop);
                    flush_hint_drop_count <= flush_hint_drop_count + 64'(flush_drop_delta);
                end
            end

            always_ff @(posedge clk) begin
                if (!rst_n) begin
                    hint_fifo_full_d <= 1'b0;
                    hint_state <= HINT_IDLE;
                    current_sel <= 1'b0;
                    current_va <= '0;
                    current_count <= '0;
                    emit_address <= '0;
                    emit_count <= '0;

                    timer_ptr <= '0;
                    timer_full_d <= 1'b0;
                    aux_flush_index <= '0;
                    flush_complete <= 1'b0;
                    mshr_occupancy <= '0;
                    mshr_highwater <= '0;
                    lookup_saw_matching_fill <= 1'b0;

                    hit_count <= '0;
                    miss_count <= '0;
                    coalesced_miss_count <= '0;
                    unique_miss_count <= '0;
                    insertion_count <= '0;
                    pa_reject_count <= '0;
                    invalid_hint_count <= '0;
                    hint_fifo_drop_count <= '0;
                    mshr_admission_drop_count <= '0;
                    timer_drop_count <= '0;
                    mshr_flush_cancel_count <= '0;
                    hint_fifo_full_cycle_count <= '0;
                    timer_full_cycle_count <= '0;
                    hint_fifo_full_episode_count <= '0;
                    timer_full_episode_count <= '0;

                    for (int slot = 0; slot < TRANSLATION_LATENCY; slot++) begin
                        timer_valid[slot] <= 1'b0;
                    end
                end else begin
                    if (flush_req_i) begin
                        flush_complete <= 1'b0;
                    end else if (cache_flush_done) begin
                        flush_complete <= 1'b1;
                    end

                    if (hint_format_invalid) begin
                        invalid_hint_count <= invalid_hint_count + 1'b1;
                    end

                    if (cache_flush_busy || flush_req_i) begin
                        hint_state <= HINT_IDLE;
                        hint_fifo_full_d <= 1'b0;
                        timer_full_d <= 1'b0;
                        timer_ptr <= '0;
                        lookup_saw_matching_fill <= 1'b0;

                        if (flush_req_i && !cache_flush_busy) begin
                            mshr_flush_cancel_count <=
                                mshr_flush_cancel_count + 64'(mshr_occupancy);
                            mshr_occupancy <= '0;
                            aux_flush_index <= '0;
                        end else if (aux_flush_index <
                                     AUX_FLUSH_W'(AUX_FLUSH_ENTRIES - 1)) begin
                            aux_flush_index <= aux_flush_index + 1'b1;
                        end

                        // The cache sweep is much longer than these auxiliary
                        // structures.  Clearing one entry per cycle avoids a
                        // high-fanout single-cycle CSR flush path.
                        if (int'(aux_flush_index) < TRANSLATION_LATENCY) begin
                            timer_valid[TIMER_PTR_W'(aux_flush_index)] <= 1'b0;
                        end

                    end else begin
                        aux_flush_index <= '0;
                        // A fill can retire its MSHR after this lookup sampled
                        // OLD_DATA. Remember it until this fragment retires,
                        // even if other VPNs finish in the intervening cycles.
                        if (hint_state != HINT_LOOKUP_WAIT)
                            lookup_saw_matching_fill <= 1'b0;
                        else if (mshr_release_event && cache_insert_vpn == fragment_vpn)
                            lookup_saw_matching_fill <= 1'b1;
                        hint_fifo_full_d <= hint_fifo_full;
                        timer_full_d <= timer_valid[timer_ptr] &&
                            !mshr_release_event;

                        if (hint_fifo_full) begin
                            hint_fifo_full_cycle_count <=
                                hint_fifo_full_cycle_count + 1'b1;
                        end
                        if (hint_fifo_full && !hint_fifo_full_d) begin
                            hint_fifo_full_episode_count <=
                                hint_fifo_full_episode_count + 1'b1;
                        end
                        if (timer_valid[timer_ptr] && !mshr_release_event) begin
                            timer_full_cycle_count <=
                                timer_full_cycle_count + 1'b1;
                        end
                        if (timer_valid[timer_ptr] && !mshr_release_event &&
                            !timer_full_d) begin
                            timer_full_episode_count <=
                                timer_full_episode_count + 1'b1;
                        end

                        if (!hint_push && hint_push_req &&
                            !hint_format_invalid) begin
                            hint_fifo_drop_count <=
                                hint_fifo_drop_count + 1'b1;
                        end

                        if (hint_pop) begin
                            current_sel <= hint_fifo_q[80];
                            current_va <= hint_fifo_q[79:16];
                            current_count <= hint_fifo_q[15:0];
                            hint_state <= HINT_LOOKUP_REQ;
                        end

                        if ((hint_state == HINT_LOOKUP_REQ) &&
                            cache_lookup_ready) begin
                            hint_state <= HINT_LOOKUP_WAIT;
                        end

                        if ((hint_state == HINT_LOOKUP_WAIT) &&
                            cache_rsp_valid) begin
                            // N+6/7: advance the cursor independently of the PA
                            // guard. The hit payload below owns the old fragment.
                            current_va <= {16'b0, next_page, 12'b0};
                            current_count <= remaining_lines;
                            if (cache_rsp_hit) begin
                                hit_count <= hit_count + 1'b1;
                                emit_address <= {12'b0, translated_pa};
                                emit_count <= {9'b0, lookup_lines};
                                hit_above_lower_bound <= {12'b0, translated_pa} >= configured_pa_start;
                                hit_below_upper_bound <= {12'b0, translated_last_byte} < configured_pa_end[63:0]
                                    && !configured_pa_end[64] && configured_span_nonzero;
                                hint_state <= HINT_CHECK_RANGE;
                            end else begin
                                miss_count <= miss_count + 1'b1;
                                hint_state <= (remaining_lines == 0) ?
                                    HINT_IDLE : HINT_LOOKUP_REQ;
                                if (!translation_subtract_valid) begin
                                    pa_reject_count <= pa_reject_count + 1'b1;
                                end else if (coalesce_event) begin
                                    coalesced_miss_count <=
                                        coalesced_miss_count + 1'b1;
                                end else if (mshr_drop_event) begin
                                    mshr_admission_drop_count <=
                                        mshr_admission_drop_count + 1'b1;
                                end else begin
                                    hint_state <= HINT_MISS_RESERVE;
                                end
                            end
                        end

                        // Unique cold misses alone take an extra edge. A flush
                        // before this edge cancels the still-active hint.
                        if (hint_state == HINT_MISS_RESERVE) begin
                            if (timer_drop_event)
                                timer_drop_count <= timer_drop_count + 1'b1;
                            hint_state <= (current_count == 0) ? HINT_IDLE : HINT_LOOKUP_REQ;
                        end

                        // N+7/8: qualify the held payload. A ready engine takes
                        // it at N+8/9. Backpressure holds this fragment in EMIT.
                        if (hint_state == HINT_CHECK_RANGE) begin
                            if (hit_above_lower_bound && hit_below_upper_bound) begin
                                hint_state <= HINT_EMIT;
                            end else begin
                                pa_reject_count <= pa_reject_count + 1'b1;
                                hint_state <= (current_count == 0) ? HINT_IDLE : HINT_LOOKUP_REQ;
                            end
                        end
                        if (hint_valid_o) begin
                            hint_state <= (current_count == 0) ?
                                HINT_IDLE : HINT_LOOKUP_REQ;
                        end

                        if (mshr_allocate_event) begin
                            timer_valid[timer_ptr] <= 1'b1;
                            unique_miss_count <= unique_miss_count + 1'b1;
                        end

                        if (mshr_release_event) begin
                            // Allocation may reuse the slot being serviced on
                            // this edge. Keep its new timer reachable instead
                            // of clearing it after the allocation above.
                            if (!mshr_allocate_event) begin
                                timer_valid[timer_ptr] <= 1'b0;
                            end
                        end

                        case ({mshr_allocate_event, mshr_release_event})
                            2'b10: mshr_occupancy <= mshr_occupancy + 1'b1;
                            2'b01: mshr_occupancy <= mshr_occupancy - 1'b1;
                            default: begin end
                        endcase
                        if (mshr_allocate_event && !mshr_release_event &&
                            (mshr_occupancy + 1'b1 > mshr_highwater)) begin
                            mshr_highwater <= mshr_occupancy + 1'b1;
                        end

                        timer_ptr <= timer_next_ptr;
                        if (cache_insert_commit) begin
                            insertion_count <= insertion_count + 1'b1;
                        end
                    end
                end
            end

            // synthesis translate_off
            initial begin
                if (HINT_FIFO_DEPTH != 32) begin
                    $fatal(1, "WPPP generated hint FIFO depth is fixed at 32");
                end
                if ((TRANSLATION_LATENCY < 1) ||
                    (TRANSLATION_LATENCY > CACHE_SETS)) begin
                    $fatal(1,
                        "WPPP translation delay must fit in the cache flush sweep");
                end
                if ((MAX_HINT_CACHELINES < 1) || (MAX_HINT_CACHELINES > 65535)) begin
                    $fatal(1, "WPPP hint count limit must fit in 16 bits");
                end
                if ((MSHR_SETS != 32) || (MSHR_WAYS != 8)) begin
                    $fatal(1, "First-version WPPP MSHR geometry is 32x8");
                end
            end
            // synthesis translate_on
        end
    endgenerate
endmodule
