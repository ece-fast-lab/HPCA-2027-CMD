// One CXL port of ed_top_wrapper_typ2. The HPPB control functions occupy
// separate read/write leaves in hardware and are grouped on one interface here.
module mux_tree(input logic clk, rst_n, axi_ports wp, hp, ctl, mem);
    axi_ports inner();
    axi_arbiter #(.ARB_BIT_POS(10)) hppb_merge(
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n), .axi_r_ch(inner), .axi_w_ch(inner),
        .p0_axi_r_ch(ctl), .p0_axi_w_ch(ctl), .p1_axi_r_ch(hp), .p1_axi_w_ch(hp));
    axi_arbiter #(.ARB_BIT_POS(11)) shared_merge(
        .axi4_mm_clk(clk), .axi4_mm_rst_n(rst_n), .axi_r_ch(mem), .axi_w_ch(mem),
        .p0_axi_r_ch(wp), .p0_axi_w_ch(wp), .p1_axi_r_ch(inner), .p1_axi_w_ch(inner));
endmodule
