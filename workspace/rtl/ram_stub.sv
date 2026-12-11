/* verilator lint_off UNUSED */
module ram_stub (
    input  logic        clk,
    input  logic        rst_n,
    input  logic        s_axi_awvalid,
    output logic        s_axi_awready,
    input  logic [31:0] s_axi_awaddr,
    input  logic        s_axi_wvalid,
    output logic        s_axi_wready,
    input  logic [31:0] s_axi_wdata,
    output logic        s_axi_bvalid,
    input  logic        s_axi_bready,
    input  logic        s_axi_arvalid,
    output logic        s_axi_arready,
    input  logic [31:0] s_axi_araddr,
    output logic        s_axi_rvalid,
    input  logic        s_axi_rready,
    output logic [31:0] s_axi_rdata,
    input  logic [3:0]  s_axi_wstrb,
    output logic [1:0]  s_axi_bresp,
    output logic [1:0]  s_axi_rresp
);
    assign s_axi_awready = rst_n;
    assign s_axi_wready  = rst_n;
    assign s_axi_arready = rst_n;
    assign s_axi_rdata   = 32'hDEAD_BEEF;
    assign s_axi_bresp   = 2'b00;
    assign s_axi_rresp   = 2'b00;

    // Write response: raised on the clock edge after AW+W handshake, held
    // until the master accepts it (AXI: B must follow both AW and W).
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) s_axi_bvalid <= 1'b0;
        else if (s_axi_awvalid && s_axi_awready && s_axi_wvalid && s_axi_wready)
            s_axi_bvalid <= 1'b1;
        else if (s_axi_bvalid && s_axi_bready) s_axi_bvalid <= 1'b0;
    end

    // Read response: raised on the clock edge after AR handshake, held
    // until the master accepts it (AXI: R must follow AR).
    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) s_axi_rvalid <= 1'b0;
        else if (s_axi_arvalid && s_axi_arready) s_axi_rvalid <= 1'b1;
        else if (s_axi_rvalid && s_axi_rready)   s_axi_rvalid <= 1'b0;
    end
endmodule
/* verilator lint_on UNUSED */
