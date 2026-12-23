// Hand-written GCD: the same algorithm as bh/GCD.bs (Euclid by subtraction, one step per
// clock cycle), written directly in Verilog. formal/eq_gcd.sv checks that it behaves like
// bsc's mkGCD (rtl_gen/mkGCD.v) on every cycle after reset, for callers that keep bsc's
// contract (start only while ready): the same ready and done, and the same result while
// done (result is not compared while busy).
//
// It lives in formal/, not rtl/: everything in rtl/ is compiled into every simulation and
// linted together, where a second top-level module would fail lint (MULTITOP).
module gcd_hand (
    input  wire        clk,
    input  wire        rst_n,   // synchronous, active low
    input  wire [15:0] a,
    input  wire [15:0] b,
    input  wire        start,   // load a and b; only while ready
    output wire        ready,   // idle: start is accepted
    output wire [15:0] result,
    output wire        done     // result is valid
);
    reg [15:0] x;
    reg [15:0] y;

    assign ready  = (y == 16'd0);
    assign done   = (y == 16'd0);
    assign result = x;

    always @(posedge clk) begin
        if (!rst_n) begin
            x <= 16'd0;
            y <= 16'd0;
        end else if (start) begin
            x <= a;
            y <= b;
        end else if (y != 16'd0) begin
            if (x > y) begin  // swap
                x <= y;
                y <= x;
            end else begin    // subtract
                y <= y - x;
            end
        end
    end
endmodule
