module wppp_hint_snoop #(
    // The CMD-P production format is {VA[47:0], count[15:0]}.
    // PACKED_HINT_FORMAT retains the earlier {6'b0, count[15:0], VA[47:6]}
    // experiment for explicit compatibility builds.
    // Legacy mode exists only for the pre-translation integration regression,
    // whose stimulus is {count[13:0], direct_PA[49:0]}.
    parameter bit LEGACY_HINT_FORMAT = 1'b0,
    parameter int MAX_HINT_CACHELINES = 65535,
    parameter bit PACKED_HINT_FORMAT = 1'b0
) (
    input  logic         clk,
    input  logic         rst_n,

    input  logic         host_awvalid,
    input  logic         host_awready,
    input  logic         host_wvalid,
    input  logic         host_wready,
    input  logic [51:0]  host_awaddr,
    input  logic [511:0] host_wdata,
    input  logic [63:0]  hint_mech_addr,
    input  logic         feature_mode,
    input  logic [63:0]  feature_base,
    input  logic [63:0]  feature_row,

    output logic         hint_enq_sel,
    output logic [63:0]  hint_enq_address,
    output logic [15:0]  hint_enq_num_of_cl,
    output logic         hint_enq_invalid,

    output logic [63:0] hint_line_accepted_count,
    output logic [63:0] hint_line_busy_drop_count,
    output logic [63:0] hint_line_unpaired_count,
    output logic [63:0]  hint_line_drop_count,
    output logic [63:0]  hint_line_full_cycle_count,
    output logic [63:0]  hint_line_full_episode_count
);
    logic [3:0]                 hint_mech_data_ptr;
    logic                       hint_mech_valid;
    logic [511:0]               hint_mech_data;
    logic                       wppp_sel;
    logic [63:0]                active_hint_word;
    logic [15:0]                active_hint_count;
    logic [63:0]                active_hint_address;
    logic                       active_hint_unused;
    logic                       hint_page_write;

    // Passive tap on the coupled, single-beat host memory bridge. The
    // bridge shares READY between AW and W. A held address is observable
    // for many cycles, but only a paired transfer can carry a packet.
    logic hint_aw_fire, hint_pair_fire;
    assign hint_aw_fire = hint_page_write && host_awready;
    assign hint_pair_fire = hint_aw_fire && host_wvalid && host_wready;
    assign active_hint_word =
        hint_mech_data[(hint_mech_data_ptr[2:0] * 64) +: 64];
    assign active_hint_count = LEGACY_HINT_FORMAT ?
        {2'b0, active_hint_word[63:50]} :
        (PACKED_HINT_FORMAT ? active_hint_word[57:42] : active_hint_word[15:0]);
    assign active_hint_address = LEGACY_HINT_FORMAT ?
        {14'b0, active_hint_word[49:0]} :
        (PACKED_HINT_FORMAT ? {16'b0, active_hint_word[41:0], 6'b0} :
                             {16'b0, active_hint_word[63:16]});
    assign active_hint_unused = PACKED_HINT_FORMAT ?
        (active_hint_count == 0) : (active_hint_address == 0);
    assign hint_page_write = host_awvalid &&
        (hint_mech_addr[51:12] == host_awaddr[51:12]);

    // FID1 uses sixteen 32-bit IDs in ascending byte order. Zero is
    // padding. Snapshot the row-zero VA, size and bound for a whole line.
    logic packet_ids, packet_bad;
    logic [41:0] packet_base_cl;
    logic [31:0] packet_max_id;
    logic [4:0] packet_lines;
    wire select_ids = feature_mode && !LEGACY_HINT_FORMAT && !PACKED_HINT_FORMAT;
    wire last_slot = packet_ids ? (&hint_mech_data_ptr) : (&hint_mech_data_ptr[2:0]);

    // Separate the lane mux, row scaling and VA add. The carry is preserved
    // through the add. The ATC also checks the end of the row against 2^48.
    logic id_valid, id_sel, scaled_valid, scaled_sel, scaled_bad;
    logic [31:0] id;
    logic mul_valid, mul_sel, mul_bad;
    logic [19:0] mul_lo, mul_hi;
    logic [41:0] mul_base_cl;
    logic [4:0] mul_lines;
    logic [35:0] scaled_offset_cl;
    logic [41:0] scaled_base_cl;
    logic [4:0] scaled_lines;
    logic row_valid, row_sel, row_bad;
    logic [42:0] row_va_cl;
    logic [4:0] row_lines;
    // Back-to-back ID packets can overlap the arithmetic. A switch back
    // to the unpipelined format must leave its first output slot free.
    wire snoop_busy = hint_mech_valid || (!select_ids && (id_valid || mul_valid || scaled_valid));

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            id_valid <= 1'b0;
            mul_valid <= 1'b0;
            scaled_valid <= 1'b0;
            row_valid <= 1'b0;
        end else begin
            id_valid <= hint_mech_valid && packet_ids;
            id <= hint_mech_data[hint_mech_data_ptr * 32 +: 32];
            id_sel <= wppp_sel;

            // At the earliest next capture this stage still sees the old
            // packet's registers for its last ID.
            // Two registered 16 x 5 products. For 1..16 lines each
            // fits in 20 bits, even when the feature ID is 0xffffffff.
            mul_valid <= id_valid && (id != 0);
            mul_sel <= id_sel;
            mul_base_cl <= packet_base_cl;
            mul_lines <= packet_lines;
            mul_bad <= packet_bad || (id > packet_max_id);
            mul_lo <= id[15:0] * packet_lines;
            mul_hi <= id[31:16] * packet_lines;

            scaled_valid <= mul_valid;
            scaled_sel <= mul_sel;
            scaled_base_cl <= mul_base_cl;
            scaled_lines <= mul_lines;
            scaled_bad <= mul_bad;
            scaled_offset_cl <= {mul_hi, 16'b0} + {16'b0, mul_lo};

            row_valid <= scaled_valid;
            row_sel <= scaled_sel;
            row_lines <= scaled_lines;
            row_bad <= scaled_bad;
            row_va_cl <= {1'b0, scaled_base_cl} + {7'b0, scaled_offset_cl};
        end
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            hint_mech_data_ptr <= '0;
            hint_mech_valid <= 1'b0;
            packet_ids <= 1'b0;
            hint_mech_data <= '0;
            wppp_sel <= 1'b1;
            hint_line_drop_count <= '0;
            hint_line_accepted_count <= '0;
            hint_line_busy_drop_count <= '0;
            hint_line_unpaired_count <= '0;
            hint_line_full_cycle_count <= '0;
            hint_line_full_episode_count <= '0;
        end else begin
            if (hint_mech_valid) begin
                hint_mech_data_ptr <= hint_mech_data_ptr + 1'b1;
                wppp_sel <= ~wppp_sel;
                hint_line_full_cycle_count <=
                    hint_line_full_cycle_count + 1'b1;
            end

            if (hint_mech_valid && last_slot) begin
                hint_mech_valid <= 1'b0;
            end

            // The configured address identifies a 4 KiB hint page. Any write
            // within that page carries one packet in the selected format.
            // Preserve CSR 86: matching address-valid cycles while occupied.
            if (hint_page_write && snoop_busy)
                hint_line_drop_count <= hint_line_drop_count + 1'b1;
            if (hint_aw_fire && !hint_pair_fire)
                hint_line_unpaired_count <= hint_line_unpaired_count + 1'b1;
            if (hint_pair_fire) begin
                hint_line_accepted_count <= hint_line_accepted_count + 1'b1;
                if (!snoop_busy) begin
                    hint_mech_data_ptr <= '0;
                    hint_mech_valid <= 1'b1;
                    hint_mech_data <= host_wdata;
                    packet_ids <= select_ids;
                    packet_base_cl <= feature_base[47:6];
                    packet_lines <= feature_row[4:0];
                    packet_max_id <= feature_row[63:32];
                    packet_bad <= (feature_base == 0) || (feature_base[63:48] != 0) ||
                                  (feature_base[5:0] != 0) || (feature_row[31:5] != 0) ||
                                  (feature_row[4:0] == 0) || (feature_row[4:0] > 16) ||
                                  (feature_row[4:0] > MAX_HINT_CACHELINES);
                    wppp_sel <= ~wppp_sel;
                    hint_line_full_episode_count <=
                        hint_line_full_episode_count + 1'b1;
                end else begin
                    // The final slot still owns the buffer on its last edge.
                    hint_line_busy_drop_count <= hint_line_busy_drop_count + 1'b1;
                end
            end
        end
    end

    always_comb begin
        hint_enq_sel = wppp_sel;
        hint_enq_address = '0;
        hint_enq_num_of_cl = '0;
        hint_enq_invalid = 1'b0;
        if (row_valid) begin
            hint_enq_sel = row_sel;
            hint_enq_invalid = row_bad || row_va_cl[42];
            if (!hint_enq_invalid) begin
                hint_enq_address = {16'b0, row_va_cl[41:0], 6'b0};
                hint_enq_num_of_cl = {11'b0, row_lines};
            end
        end else if (hint_mech_valid && !packet_ids) begin
            if (LEGACY_HINT_FORMAT) begin
                hint_enq_address = active_hint_address;
                hint_enq_num_of_cl = active_hint_count;
            end else if (!active_hint_unused) begin
                hint_enq_invalid =
                    (active_hint_count == 0) ||
                    (active_hint_count > 16'(MAX_HINT_CACHELINES)) ||
                    (active_hint_address[5:0] != 0) ||
                    (PACKED_HINT_FORMAT && (active_hint_word[63:58] != 0));
                if (!hint_enq_invalid) begin
                    hint_enq_address = active_hint_address;
                    hint_enq_num_of_cl = active_hint_count;
                end
            end
        end
    end

    // synthesis translate_off
    initial begin
        if ((MAX_HINT_CACHELINES < 1) || (MAX_HINT_CACHELINES > 65535)) begin
            $fatal(1, "WPPP hint count limit must fit in 16 bits");
        end
        if (LEGACY_HINT_FORMAT && PACKED_HINT_FORMAT) begin
            $fatal(1, "WPPP hint compatibility formats are mutually exclusive");
        end
    end
    // synthesis translate_on
endmodule
