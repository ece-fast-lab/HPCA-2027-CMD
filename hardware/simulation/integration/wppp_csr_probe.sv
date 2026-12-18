`timescale 1ns/1ps
// Exercise actual production aggregation, held-bus CDC, AVMM read mux and
// byte masks with unrelated clock edges. The parent generates engine events.
module wppp_csr_probe (
    input logic clk, rst_n, unmatched,
    input logic [63:0] ok_count, abort_count,
    output wire feature_mode,
    output wire [63:0] feature_base, feature_row, translation_offset
);
    bit csr_clk, read, write, migrate;
    always #3.93 csr_clk=!csr_clk;
    logic [63:0] stats[0:25];
    bit [1:0] queued, write_valid, write_ready;
    bit [63:0] accepted, dropped, unpaired;
    wire [63:0] exported[0:35], abort_sum, success_sum, result_data;
    logic [63:0] ok1, abort1;
    logic [9:0] outstanding0, outstanding1;
    logic [1:0] faults;
    logic [21:0] address;
    logic [7:0] mask;
    logic [63:0] write_data = '1;
    wire valid, waitrequest;
    wppp_csr_snapshot telemetry(
        .src_clk(clk),.src_rst_n(rst_n),.dst_clk(csr_clk),.dst_rst_n(rst_n),
        .src_stats(stats),.abort0(abort_count),.abort1(abort1),
        .success0(ok_count),.success1(ok1),.outstanding0,.outstanding1,
        .unmatched({1'b0,unmatched}),.credit_fault(faults),
        .hint_accepted(accepted),.hint_busy_drops(dropped),.hint_unpaired(unpaired),
        .write_queued(queued),.write_valid,.write_ready,
        .dst_stats(exported),.abort_sum,.success_sum
    );
    ex_default_csr_top csr(
        .csr_avmm_clk(csr_clk),.csr_avmm_rstn(rst_n),.csr_avmm_waitrequest(waitrequest),
        .csr_avmm_readdata(result_data),.csr_avmm_readdatavalid(valid),
        .csr_avmm_writedata(write_data),.csr_avmm_poison(1'b0),.csr_avmm_address(address),
        .csr_avmm_write(write),.csr_avmm_read(read),.csr_avmm_byteenable(mask),
        .afu_clk(clk),.cxlip2iafu_read_eclk_chan0(1'b0),.cxlip2iafu_read_eclk_chan1(1'b0),
        .cxlip2iafu_write_eclk_chan0(1'b0),.cxlip2iafu_write_eclk_chan1(1'b0),
        .page_mig_addr_en(migrate),.page_mig_addr('0),
        .prefetch_abt_cnt(abort_sum),.prefetch_ok_cnt(success_sum),
        .csr_wppp_feature_mode(feature_mode),.csr_wppp_feature_base(feature_base),
        .csr_wppp_feature_row(feature_row),.csr_wppp_translation_offset(translation_offset),
        .wppp_translation_status(64'd5),.wppp_translation_stats(exported)
    );
    localparam logic [63:0] IMAGE = {16'h5750,8'd1,8'd2,4'd4,
                                     4'(wppp_atc_config::WARM_HIT_CYCLES),24'b0};
    initial begin
        mask='1; address='0; abort1='0; ok1='0;
        outstanding0='0; outstanding1='0; faults='0;
        for(int i=0;i<26;i++) stats[i]=64'h80000000deadbe00+i;
    end
    task automatic check_read(input int index, input logic [63:0] expected,
                              input logic [7:0] enables=8'hff);
        @(negedge csr_clk);
        address=22'(index*8); read=1; mask=enables;
        do @(negedge csr_clk); while (waitrequest);
        if (valid!==1 || result_data!==expected)
            $fatal(1,"CSR %0d read %h expected %h valid=%b", index,result_data,expected,valid);
        read=0; mask='1;
        @(negedge csr_clk);
    endtask
    task automatic wr(input int index, input logic [63:0] value, input logic [7:0] enables=8'hff);
        @(negedge csr_clk);
        write_data=value; mask=enables;
        address=22'(index*8); write=1;
        do @(negedge csr_clk); while(waitrequest);
        write=0; mask='1;
        @(negedge csr_clk);
    endtask
    task automatic check_write_ignored(input int index, input logic [63:0] expected);
        wr(index,'1);
        check_read(index,expected);
    endtask
    task automatic configure_ids(input logic [63:0] base, delta, layout);
        check_read(105,64'h46494431_00000000);
        check_read(106,0);
        check_read(107,0);
        wr(60,0);
        wr(66,delta);
        wr(106,base,8'h0f);
        wr(106,base,8'hf0);
        wr(107,layout,8'hf0);
        wr(107,layout,8'h0f);
        wr(105,'1,8'hfe);
        check_read(105,64'h46494431_00000000);
        wr(105,'1);
        wr(60,64'h80000000);
        // All configuration fields must stay locked while admission is on.
        wr(105,0);
        wr(106,0);
        wr(107,0);
        check_read(105,64'h46494431_00000001);
        check_read(106,base);
        check_read(107,layout);
        check_read(66,delta);
        if ({feature_mode,feature_base,feature_row,translation_offset} !== {1'b1,base,layout,delta})
            $fatal(1,"FID1 CSR wiring");
    endtask
    task automatic settle;
        repeat(100) @(negedge clk);
    endtask
    task automatic write_activity;
        // High bits, byte-enable reads and writes to the read-only extension.
        @(negedge clk);
        accepted=64'h1_0000_0007; dropped=64'h1_0000_0001; unpaired=64'hface_8765_1234_0004;
        force telemetry.write_monitor[0].transfers=64'hffff_ffff;
        #0.1;
        release telemetry.write_monitor[0].transfers;
        // All 64 combinations of queued/valid/ready on the two ports.
        for(int i=0;i<64;i++) begin
            {queued,write_valid,write_ready}=6'(i);
            @(negedge clk);
        end
        // Different totals per port expose swapped wiring.
        queued=2'b01; write_valid=2'b10; write_ready=2'b01;
        repeat(5) @(negedge clk);
        queued=0; write_ready=2'b10;
        repeat(3) @(negedge clk);
        write_ready=0; write_valid=0;
        settle();
        check_write_ignored(96,accepted);
        check_read(97,dropped);
        check_read(98,64'h1_0000_000f);
        check_read(99,16);
        check_read(100,13);
        check_read(101,19);
        check_read(102,21);
        check_read(103,8);
        check_read(104,64'hface_8765_0000_0000,8'hf0);
        check_write_ignored(104,unpaired);
        accepted=0; dropped=0; unpaired=0;
    endtask
    task automatic pfn_wrap;
        // Prime only the counter. Drive the actual buffer to overflow twice.
        @(negedge csr_clk);
        force csr.ex_default_csr_avmm_slave_inst.h_pfn_overflow_counter=64'hffff_ffff;
        #0.1;
        release csr.ex_default_csr_avmm_slave_inst.h_pfn_overflow_counter;
        migrate=1;
        repeat(1025) @(negedge csr_clk);
        migrate=0;
        repeat(3) @(negedge csr_clk);
        check_read(7,64'h1_0000_0001);
        check_read(6,64'h0001_03ff_0000_0000);
    endtask
endmodule
