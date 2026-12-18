// Synchronous simple-dual-port M20K. Callers bypass or exclude same-address
// reads and writes. Validity is maintained separately from the payload.
module wppp_atc_sdp_ram #(
    parameter int WIDTH = 84,
    parameter int DEPTH = 440
) (
    input  logic                     clk,
    input  logic                     write_enable,
    input  logic [$clog2(DEPTH)-1:0] write_address,
    input  logic [WIDTH-1:0]         write_data,
    input  logic [$clog2(DEPTH)-1:0] read_address,
    output logic [WIDTH-1:0]         read_data
);
    (* ramstyle = "M20K, no_rw_check" *) logic [WIDTH-1:0] words [0:DEPTH-1];
    always_ff @(posedge clk) begin
        if (write_enable)
            words[write_address] <= write_data;
        read_data <= words[read_address];
    end
endmodule
