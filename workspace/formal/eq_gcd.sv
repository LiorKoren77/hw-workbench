// Equivalence check (a miter): bsc's mkGCD (rtl_gen/mkGCD.v, from bh/GCD.bs) against the
// hand-written gcd_hand (formal/gcd_hand.v). Both get the same clock, reset and inputs;
// the solver chooses the inputs freely on every cycle, and the asserts say the two
// designs' outputs agree on every cycle after the first reset.
//
//   formal_check files=[rtl_gen/mkGCD.v, formal/gcd_hand.v, formal/eq_gcd.sv] top=eq_gcd
//     mode=bmc depth=6                     a quick search for a difference (deeper BMC
//                                          gets slow fast: depth 8 ~10 s, depth 10 ~80 s)
//     mode=prove engine=abc_pdr            the proof, for every cycle (~1 s)
//     mode=cover                           the check is not vacuous: a computation
//                                          starts and finishes with a non-zero result
module eq_gcd (
    input wire        clk,
    input wire        rst_n_in,  // the solver may also reset both at any later cycle
    input wire [15:0] in_a,
    input wire [15:0] in_b,
    input wire        go         // start a computation
);
    // Reset both in the first cycle, so they start from the same state.
    reg init = 1'b1;
    always @(posedge clk) init <= 1'b0;
    wire rst_n = rst_n_in && !init;

    // bsc's side: an Action method is an EN_ input with a RDY_ output; a value method is
    // an output with a RDY_ output.
    wire        bsv_rdy_start;
    wire        bsv_rdy_result;
    wire [15:0] bsv_result;
    mkGCD bsv (
        .CLK(clk), .RST_N(rst_n),
        .start_1(in_a), .start_2(in_b), .EN_start(go), .RDY_start(bsv_rdy_start),
        .result(bsv_result), .RDY_result(bsv_rdy_result)
    );

    wire        hand_ready;
    wire        hand_done;
    wire [15:0] hand_result;
    gcd_hand hand (
        .clk(clk), .rst_n(rst_n),
        .a(in_a), .b(in_b), .start(go), .ready(hand_ready),
        .result(hand_result), .done(hand_done)
    );

    // bsc's contract: an Action method is enabled only while it is ready. Without this the
    // solver would call start on a busy mkGCD, which bsc's own callers never do.
    always @(*) assume (!go || bsv_rdy_start);

    // Not vacuous: the assumptions and the reset still let a computation start and
    // finish (a mistake in them could make every check PASS without testing anything).
    reg was_busy = 1'b0;
    always @(posedge clk) if (!init && !bsv_rdy_start) was_busy <= 1'b1;
    always @(*) begin
        if (!init) begin
            cover (!bsv_rdy_start);                                  // a computation runs
            cover (was_busy && bsv_rdy_result && bsv_result != 16'd0); // and finishes
        end
    end

    // The outputs agree on every cycle after the first reset. A value method's result is
    // compared only while it is ready (otherwise it is undefined).
    always @(*) begin
        if (!init) begin
            assert (hand_ready == bsv_rdy_start);
            assert (hand_done == bsv_rdy_result);
            if (bsv_rdy_result)
                assert (hand_result == bsv_result);
        end
    end
endmodule
