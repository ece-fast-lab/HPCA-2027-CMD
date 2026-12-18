module wppp_hb_req
import wppprefetch_pkg::*;
(
    input logic axi4_mm_clk,
    input logic axi4_mm_rst_n,
    
    // req only need ar information, read address channel
    output logic [11:0]               arid,
    output logic [63:0]               araddr,   // output nc read address
    output logic [9:0]                arlen,    // must tie to 10'd0
    output logic [2:0]                arsize,   // must tie to 3'b110
    output logic [1:0]                arburst,  // must tie to 2'b00
    output logic [2:0]                arprot,   // must tie to 3'b000
    output logic [3:0]                arqos,    // must tie to 4'b0000
    output logic [5:0]                aruser,   // 4'b0000": non-cacheable, 4'b0001: cacheable shared, 4'b0010: cachebale owned
    output logic                      arvalid,
    output logic [3:0]                arcache,  // must tie to 4'b0000
    output logic [1:0]                arlock,   // must tie to 2'b00
    output logic [3:0]                arregion, // must tie to 4'b0000
    input                             arready,

    // other signals
	input logic [63:0] start_address_i, 	        // user defined starting address
    input logic enable_prefetch_i,
	input logic [33:0] address_lower_i,		// 16GB range
	input logic [33:0] address_upper_i,		// 16GB range
    input logic enqueue_valid_i,
    input logic [63:0] enqueue_address_i,       // enqueued physical address, 64 bits
    input logic [15:0] enqueue_num_of_cl_i,      // number of cache lines to enqueue, 9 bits


    // input logic start_prefetch,
    // input [63:0] prefetch_page_addr,
    // output logic addr_issued,
    // output logic get_next_addr,
    input logic lut_in_use,
    input logic abort_op,
    output logic range_drop,
    output logic write_lut, // writing the LUT entry

    output logic [63:0] hint_fifo_drop_count,
    output logic [63:0] hint_fifo_full_cycle_count,
    output logic [63:0] hint_fifo_full_episode_count,
    output logic        hint_fifo_ready,
    output logic [9:0]  next_arid
);
/* const */
assign  arlen        = '0   ;
assign  arsize       = 3'b110   ; // must tie to 3'b110
assign  arburst      = '0   ;
assign  arprot       = '0   ;
assign  arqos        = '0   ;
assign  arcache      = '0   ;
assign  arlock       = '0   ;
assign  arregion     = '0   ;

/* internal */
logic [9:0] curr_arid; // 10 bit arid counter, max 1024 requests
logic [72:0] fifo_in_up, fifo_out_up;
logic enq_ok;
logic queue_full, queue_empty, dequeue_valid;
logic active_valid;
logic [15:0] lines_remaining;
logic [63:0] active_base_addr;
logic [63:0] addr_low_limit, addr_up_limit;
logic active_addr_in_range;
logic launch_valid;
logic ar_pending;
logic ar_fire;
logic [63:0] held_araddr;
logic queue_full_d;
(*preserve_for_debug *) logic [7:0] usedw;

fifo_73b_256d_sclr hint_fifo(
	.sclr(!axi4_mm_rst_n),
	.data(fifo_in_up/*fifo_in*/),
	.wrreq(enq_ok),
	.rdreq(dequeue_valid),
	.clock(axi4_mm_clk),
	.q(fifo_out_up/*fifo_out*/),
	.usedw(usedw),
	.full(queue_full),
	.empty(queue_empty)
);

// Transfer FIFO-head ownership into a stable active context. The FIFO entry is
// no longer the live source of an AXI request and can be popped immediately.
assign dequeue_valid = axi4_mm_rst_n & ~active_valid & ~queue_empty;

// Register the current line so the range-to-ARVALID path starts at a register.
assign active_addr_in_range = (active_base_addr[5:0] == 0) &&
    (active_base_addr >= addr_low_limit) && ((active_base_addr | 64'd63) < addr_up_limit);
// Honor a previously presented AR even if software changes the window.
// Drop only the unissued remainder, once issue resumes.
assign range_drop = active_valid && enable_prefetch_i && !ar_pending &&
                    (!active_addr_in_range || lines_remaining == 0);
assign launch_valid = active_valid & enable_prefetch_i & active_addr_in_range & (lines_remaining != 0) &
                      ~abort_op & ~lut_in_use;

// The fall-through path retains one-request-per-cycle throughput. If READY is
// low at a sampling edge, ar_pending captures the complete payload and keeps
// VALID asserted even if enable/abort/range/LUT controls subsequently change.
assign arvalid = ar_pending | launch_valid;
// The cursor advances only on AR acceptance, so it also holds the pending ID.
assign arid = {2'b0, curr_arid};
assign araddr = ar_pending ? held_araddr : active_base_addr;
assign aruser = 6'b110000; // used to be Host Bias, now it is Device Bias
assign ar_fire = arvalid & arready;
assign write_lut = ar_fire;
assign hint_fifo_ready = axi4_mm_rst_n && enable_prefetch_i && !queue_full;

// SignalTap witness. curr_arid advances only on ar_fire, so a continuous
// qualified wait is necessarily on the same ID. Bit 7 holds after 128 edges.
(* preserve_for_debug *) logic [7:0] debug_busy_id_cycles;
wire waiting_on_id = active_valid && enable_prefetch_i && active_addr_in_range &&
                     lines_remaining != 0 && !abort_op && !ar_pending &&
                     lut_in_use && arready;
always_ff @(posedge axi4_mm_clk) begin
    if (!axi4_mm_rst_n || !waiting_on_id)
        debug_busy_id_cycles <= '0;
    else if (!debug_busy_id_cycles[7])
        debug_busy_id_cycles <= debug_busy_id_cycles + 1'b1;
end

always_ff @(posedge axi4_mm_clk) begin
    if (!axi4_mm_rst_n) begin
        addr_low_limit <= '0;
        addr_up_limit <= '0;
    end
    else begin
        addr_low_limit <= start_address_i;
        addr_up_limit <= start_address_i + address_upper_i;
    end
end

/* fifo signals */
always_comb begin
    enq_ok = enqueue_valid_i && hint_fifo_ready;
    fifo_in_up = {5'b0, enqueue_num_of_cl_i, enqueue_address_i[51:0]};
end

always_ff @(posedge axi4_mm_clk) begin
    if (!axi4_mm_rst_n) begin
        curr_arid <= '0; /* arid id, up counter */
        next_arid <= 10'd1;
        active_valid <= 1'b0;
        lines_remaining <= '0;
        active_base_addr <= '0;
        ar_pending <= 1'b0;
        held_araddr <= '0;
        queue_full_d <= 1'b0;
        hint_fifo_drop_count <= '0;
        hint_fifo_full_cycle_count <= '0;
        hint_fifo_full_episode_count <= '0;
    end
    else begin
        queue_full_d <= queue_full;
        if (queue_full) begin
            hint_fifo_full_cycle_count <=
                hint_fifo_full_cycle_count + 1'b1;
        end
        if (queue_full && !queue_full_d) begin
            hint_fifo_full_episode_count <=
                hint_fifo_full_episode_count + 1'b1;
        end
        if (enqueue_valid_i && queue_full) begin
            hint_fifo_drop_count <= hint_fifo_drop_count + 1'b1;
        end

        if (dequeue_valid) begin
            active_valid <= 1'b1;
            lines_remaining <= fifo_out_up[67:52];
            active_base_addr <= {12'b0, fifo_out_up[51:0]};
        end

        if (~ar_pending & launch_valid & ~arready) begin
            ar_pending <= 1'b1;
            held_araddr <= active_base_addr;
        end
        else if (ar_pending & arready) begin
            ar_pending <= 1'b0;
        end

        if (range_drop) begin
            active_valid <= 1'b0;
        end else if (ar_fire) begin
            curr_arid <= next_arid;
            next_arid <= next_arid + 10'd1;
            lines_remaining <= lines_remaining - 1'b1;
            if (lines_remaining == 1) begin
                active_valid <= 1'b0;
            end
            else begin
                active_base_addr <= active_base_addr + 64'd64;
            end
        end
    end
end
endmodule
