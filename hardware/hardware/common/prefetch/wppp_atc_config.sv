// Production and full-geometry simulation share exactly one selection.
package wppp_atc_config;
    localparam int BANKS = 4;
    localparam int SETS = 16384;
    localparam int WAYS = 8;
    localparam bit REGISTER_BANK_RESULT = 1'b1;
    localparam int WARM_HIT_CYCLES = REGISTER_BANK_RESULT ? 9 : 8;
    localparam int COVERAGE_GIB = (BANKS * SETS * WAYS) >> 18;
endpackage
