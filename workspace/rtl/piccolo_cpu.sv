// Piccolo, a 32-bit RISC-V processor (RV32IMAC, 3 stages, 4 KB caches), as a block of this SoC.
// The processor itself is in rtl/piccolo/ (mkCPU). This starts it after a reset, and brings out its
// two AXI4 buses: imem fetches the program, dmem reads and writes data.
// The first instruction comes from address 0x1000 (see axi_ram).
module piccolo_cpu (
    input  logic        clk,
    input  logic        rst_n,
    output logic        imem_awvalid,
    input  logic        imem_awready,
    output logic [3:0]  imem_awid,
    output logic [63:0] imem_awaddr,
    output logic [7:0]  imem_awlen,
    output logic        imem_wvalid,
    input  logic        imem_wready,
    output logic [63:0] imem_wdata,
    output logic [7:0]  imem_wstrb,
    output logic        imem_wlast,
    input  logic        imem_bvalid,
    output logic        imem_bready,
    input  logic [3:0]  imem_bid,
    input  logic [1:0]  imem_bresp,
    output logic        imem_arvalid,
    input  logic        imem_arready,
    output logic [3:0]  imem_arid,
    output logic [63:0] imem_araddr,
    output logic [7:0]  imem_arlen,
    input  logic        imem_rvalid,
    output logic        imem_rready,
    input  logic [3:0]  imem_rid,
    input  logic [63:0] imem_rdata,
    input  logic [1:0]  imem_rresp,
    input  logic        imem_rlast,
    output logic        dmem_awvalid,
    input  logic        dmem_awready,
    output logic [3:0]  dmem_awid,
    output logic [63:0] dmem_awaddr,
    output logic [7:0]  dmem_awlen,
    output logic        dmem_wvalid,
    input  logic        dmem_wready,
    output logic [63:0] dmem_wdata,
    output logic [7:0]  dmem_wstrb,
    output logic        dmem_wlast,
    input  logic        dmem_bvalid,
    output logic        dmem_bready,
    input  logic [3:0]  dmem_bid,
    input  logic [1:0]  dmem_bresp,
    output logic        dmem_arvalid,
    input  logic        dmem_arready,
    output logic [3:0]  dmem_arid,
    output logic [63:0] dmem_araddr,
    output logic [7:0]  dmem_arlen,
    input  logic        dmem_rvalid,
    output logic        dmem_rready,
    input  logic [3:0]  dmem_rid,
    input  logic [63:0] dmem_rdata,
    input  logic [1:0]  dmem_rresp,
    input  logic        dmem_rlast
);
    // After rst_n, Piccolo asks for a start request and answers it when its caches are empty.
    logic start_ready, started, running;

    always_ff @(posedge clk) begin
        if (!rst_n)           started <= 1'b0;
        else if (start_ready) started <= 1'b1;
    end

    // Ports that are not named here are outputs that this SoC does not use.
    /* verilator lint_off PINMISSING */
    mkCPU u_piccolo (
        .CLK(clk),
        .RST_N(rst_n),
        .hart0_server_reset_request_put(1'b1),
        .RDY_hart0_server_reset_request_put(start_ready),
        .EN_hart0_server_reset_request_put(start_ready && !started),
        .RDY_hart0_server_reset_response_get(running),
        .EN_hart0_server_reset_response_get(running),
        .imem_master_awvalid(imem_awvalid), .imem_master_awready(imem_awready), .imem_master_awid(imem_awid), .imem_master_awaddr(imem_awaddr),
        .imem_master_awlen(imem_awlen), .imem_master_wvalid(imem_wvalid), .imem_master_wready(imem_wready), .imem_master_wdata(imem_wdata),
        .imem_master_wstrb(imem_wstrb), .imem_master_wlast(imem_wlast), .imem_master_bvalid(imem_bvalid), .imem_master_bready(imem_bready),
        .imem_master_bid(imem_bid), .imem_master_bresp(imem_bresp), .imem_master_arvalid(imem_arvalid), .imem_master_arready(imem_arready),
        .imem_master_arid(imem_arid), .imem_master_araddr(imem_araddr), .imem_master_arlen(imem_arlen), .imem_master_rvalid(imem_rvalid),
        .imem_master_rready(imem_rready), .imem_master_rid(imem_rid), .imem_master_rdata(imem_rdata), .imem_master_rresp(imem_rresp),
        .imem_master_rlast(imem_rlast),
        .dmem_master_awvalid(dmem_awvalid), .dmem_master_awready(dmem_awready), .dmem_master_awid(dmem_awid), .dmem_master_awaddr(dmem_awaddr),
        .dmem_master_awlen(dmem_awlen), .dmem_master_wvalid(dmem_wvalid), .dmem_master_wready(dmem_wready), .dmem_master_wdata(dmem_wdata),
        .dmem_master_wstrb(dmem_wstrb), .dmem_master_wlast(dmem_wlast), .dmem_master_bvalid(dmem_bvalid), .dmem_master_bready(dmem_bready),
        .dmem_master_bid(dmem_bid), .dmem_master_bresp(dmem_bresp), .dmem_master_arvalid(dmem_arvalid), .dmem_master_arready(dmem_arready),
        .dmem_master_arid(dmem_arid), .dmem_master_araddr(dmem_araddr), .dmem_master_arlen(dmem_arlen), .dmem_master_rvalid(dmem_rvalid),
        .dmem_master_rready(dmem_rready), .dmem_master_rid(dmem_rid), .dmem_master_rdata(dmem_rdata), .dmem_master_rresp(dmem_rresp),
        .dmem_master_rlast(dmem_rlast),
        .m_external_interrupt_req_set_not_clear(1'b0),
        .s_external_interrupt_req_set_not_clear(1'b0),
        .software_interrupt_req_set_not_clear(1'b0),
        .timer_interrupt_req_set_not_clear(1'b0),
        .nmi_req_set_not_clear(1'b0),
        .set_verbosity_verbosity(4'd0),
        .set_verbosity_logdelay(64'd0),
        .EN_set_verbosity(1'b0)
    );
    /* verilator lint_on PINMISSING */
endmodule
