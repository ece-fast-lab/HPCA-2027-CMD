module wppp_lut
#(
    parameter ID_WIDTH = 10,
    parameter LUT_DEPTH = 1 << ID_WIDTH
)
(
    input  logic          axi4_mm_clk,
    input  logic          axi4_mm_rst_n,
    input  logic          flush_lut,
    input  logic          write_lut, // update enable for LUT when load an addr
    input  logic          read_lut,  // update enable for LUT when read an addr
    input  logic [ID_WIDTH-1:0]   curr_arid, // id to write the LUT entry
    input  logic [63:0]   curr_araddr, // addr to write the LUT entry
    input  logic [ID_WIDTH-1:0]   curr_rid, // id to read the LUT entry
    // input  logic          req_rden,
    // input  logic          resp_rden,
    output logic          lut_valid, // indicate if the LUT entry is valid
    output logic          lut_in_use, // indicate if the LUT entry is being used
    output logic [63:0]   push_page_addr_r, // addr read from the LUT
    input  logic [ID_WIDTH-1:0] next_arid, // cursor after accepting this AR
    output logic          issue_in_use
);


// Each bank checks the next candidate in parallel with the current request.
// Only the selected bank can report busy. Issue sees this registered result
// instead of reading the entire table and writing it again in one cycle.
localparam int ROW_WIDTH = ID_WIDTH < 5 ? ID_WIDTH : 5;
localparam int BANK_SIZE = 1 << ROW_WIDTH;
localparam int BANK_COUNT = (LUT_DEPTH + BANK_SIZE - 1) / BANK_SIZE;
logic [LUT_DEPTH - 1:0] id2addr_valids;
logic [BANK_COUNT-1:0] candidate_busy;
assign lut_valid = id2addr_valids[curr_rid];
assign lut_in_use = id2addr_valids[curr_arid]; // direct query used by standalone table clients
assign issue_in_use = |candidate_busy;

for (genvar bank = 0; bank < BANK_COUNT; bank++) begin : ID_BANK
    localparam int BASE = bank * BANK_SIZE;
    localparam int ROWS = LUT_DEPTH - BASE < BANK_SIZE ? LUT_DEPTH - BASE : BANK_SIZE;
    wire [ROWS-1:0] valids = id2addr_valids[BASE +: ROWS];
    wire set_bank = write_lut && (curr_arid >> ROW_WIDTH) == bank;
    wire clear_bank = read_lut && (curr_rid >> ROW_WIDTH) == bank;

    for (genvar row = 0; row < ROWS; row++) begin : ID_ROW
        always_ff @(posedge axi4_mm_clk) begin
            if (!axi4_mm_rst_n || flush_lut ||
                (clear_bank && curr_rid[ROW_WIDTH-1:0] == ROW_WIDTH'(row)))
                id2addr_valids[BASE + row] <= 1'b0;
            else if (set_bank && curr_arid[ROW_WIDTH-1:0] == ROW_WIDTH'(row))
                id2addr_valids[BASE + row] <= 1'b1;
        end
    end

    always_ff @(posedge axi4_mm_clk) begin
        if (!axi4_mm_rst_n || flush_lut)
            candidate_busy[bank] <= 1'b0;
        else if (write_lut)
            candidate_busy[bank] <= (next_arid >> ROW_WIDTH) == bank &&
                valids[next_arid[ROW_WIDTH-1:0]] && !(read_lut && curr_rid == next_arid);
        else if (clear_bank && curr_rid == curr_arid)
            candidate_busy[bank] <= 1'b0;
    end
end

// shrink BRAM later
w4096_d64 id2addr_lut (
    .data_a    (curr_araddr),    //   input,  width = 64,    data_a.datain_a
    .q_a       (),       //  output,  width = 64,       q_a.dataout_a
    .data_b    (),    //   input,  width = 64,    data_b.datain_b
    .q_b       (push_page_addr_r),       //  output,  width = 64,       q_b.dataout_b
    .address_a ({2'b0, curr_arid}), //   input,  width = 12, address_a.address_a
    .address_b ({2'b0, curr_rid}), //   input,  width = 12, address_b.address_b
    .wren_a    (write_lut),    //   input,   width = 1,    wren_a.wren_a
    .wren_b    ('0),    //   input,   width = 1,    wren_b.wren_b
    .clock     (axi4_mm_clk),     //   input,   width = 1,     clock.clk
    .rden_a    ('0),
    .rden_b    ('1)
);

endmodule
