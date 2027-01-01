// The memory of the SoC, with one AXI4 port for the program and one for data.
//
//   0x0000_1000   boot: two instructions that jump to 0x8000_0000 (read only)
//   0x8000_0000   the RAM, KB kilobytes; the testbench writes the program here
//   elsewhere     writes are accepted and dropped, reads give 0. The testbench watches the bus for
//                 writes to 0xC000_0000: that is how a program prints a number.
//
// Each port does one burst at a time, and bursts count up in whole 64-bit words.
module axi_ram #(
    parameter int KB = 64
) (
    input  logic        clk,
    input  logic        rst_n,
    input  logic        s_imem_awvalid,
    output logic        s_imem_awready,
    input  logic [3:0]  s_imem_awid,
    input  logic [63:0] s_imem_awaddr,
    input  logic [7:0]  s_imem_awlen,
    input  logic        s_imem_wvalid,
    output logic        s_imem_wready,
    input  logic [63:0] s_imem_wdata,
    input  logic [7:0]  s_imem_wstrb,
    input  logic        s_imem_wlast,
    output logic        s_imem_bvalid,
    input  logic        s_imem_bready,
    output logic [3:0]  s_imem_bid,
    output logic [1:0]  s_imem_bresp,
    input  logic        s_imem_arvalid,
    output logic        s_imem_arready,
    input  logic [3:0]  s_imem_arid,
    input  logic [63:0] s_imem_araddr,
    input  logic [7:0]  s_imem_arlen,
    output logic        s_imem_rvalid,
    input  logic        s_imem_rready,
    output logic [3:0]  s_imem_rid,
    output logic [63:0] s_imem_rdata,
    output logic [1:0]  s_imem_rresp,
    output logic        s_imem_rlast,
    input  logic        s_dmem_awvalid,
    output logic        s_dmem_awready,
    input  logic [3:0]  s_dmem_awid,
    input  logic [63:0] s_dmem_awaddr,
    input  logic [7:0]  s_dmem_awlen,
    input  logic        s_dmem_wvalid,
    output logic        s_dmem_wready,
    input  logic [63:0] s_dmem_wdata,
    input  logic [7:0]  s_dmem_wstrb,
    input  logic        s_dmem_wlast,
    output logic        s_dmem_bvalid,
    input  logic        s_dmem_bready,
    output logic [3:0]  s_dmem_bid,
    output logic [1:0]  s_dmem_bresp,
    input  logic        s_dmem_arvalid,
    output logic        s_dmem_arready,
    input  logic [3:0]  s_dmem_arid,
    input  logic [63:0] s_dmem_araddr,
    input  logic [7:0]  s_dmem_arlen,
    output logic        s_dmem_rvalid,
    input  logic        s_dmem_rready,
    output logic [3:0]  s_dmem_rid,
    output logic [63:0] s_dmem_rdata,
    output logic [1:0]  s_dmem_rresp,
    output logic        s_dmem_rlast
);
    localparam int WORDS = KB * 128;
    localparam int AW = $clog2(WORDS);

    logic [63:0] mem[WORDS];

    function automatic logic in_ram(input logic [63:0] addr);
        return addr >= 64'h8000_0000 && addr < 64'h8000_0000 + 64'(KB) * 1024;
    endfunction

    function automatic logic [63:0] word(input logic [63:0] addr);
        if (in_ram(addr))               word = mem[addr[AW+2:3]];
        else if (addr[63:3] == 61'h200) word = 64'h0002_8067_8000_02b7;  // boot: lui t0, 0x80000; jr t0
        else                            word = 64'd0;
    endfunction

    // --- Reads, the same for both ports. The data is in a register: AXI4 wants it to stay as it is
    // until the processor takes it, also if the same word is written meanwhile. ---
    logic [63:0] i_next, d_next;  // the address of the word after this one
    logic [7:0]  i_left, d_left;

    assign s_imem_arready = !s_imem_rvalid;
    assign s_dmem_arready = !s_dmem_rvalid;
    assign s_imem_rlast   = i_left == 0;
    assign s_dmem_rlast   = d_left == 0;
    assign s_imem_rresp   = 2'b00;
    assign s_dmem_rresp   = 2'b00;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            s_imem_rvalid <= 1'b0;
        end else if (s_imem_arvalid && s_imem_arready) begin
            s_imem_rvalid <= 1'b1;
            s_imem_rid    <= s_imem_arid;
            s_imem_rdata  <= word(s_imem_araddr);
            i_next        <= s_imem_araddr + 64'd8;
            i_left        <= s_imem_arlen;
        end else if (s_imem_rvalid && s_imem_rready) begin
            s_imem_rvalid <= !s_imem_rlast;
            s_imem_rdata  <= word(i_next);
            i_next        <= i_next + 64'd8;
            i_left        <= i_left - 8'd1;
        end
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            s_dmem_rvalid <= 1'b0;
        end else if (s_dmem_arvalid && s_dmem_arready) begin
            s_dmem_rvalid <= 1'b1;
            s_dmem_rid    <= s_dmem_arid;
            s_dmem_rdata  <= word(s_dmem_araddr);
            d_next        <= s_dmem_araddr + 64'd8;
            d_left        <= s_dmem_arlen;
        end else if (s_dmem_rvalid && s_dmem_rready) begin
            s_dmem_rvalid <= !s_dmem_rlast;
            s_dmem_rdata  <= word(d_next);
            d_next        <= d_next + 64'd8;
            d_left        <= d_left - 8'd1;
        end
    end

    // --- Writes, on the data port: first the address, then the data, then the response ---
    logic        writing;
    logic [63:0] w_addr;

    assign s_dmem_awready = !writing && !s_dmem_bvalid;
    assign s_dmem_wready  = writing;
    assign s_dmem_bresp   = 2'b00;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            writing       <= 1'b0;
            s_dmem_bvalid <= 1'b0;
        end else begin
            if (s_dmem_awvalid && s_dmem_awready) begin
                writing    <= 1'b1;
                w_addr     <= s_dmem_awaddr;
                s_dmem_bid <= s_dmem_awid;
            end
            if (s_dmem_wvalid && s_dmem_wready) begin
                if (in_ram(w_addr))
                    for (int b = 0; b < 8; b++)
                        if (s_dmem_wstrb[b]) mem[w_addr[AW+2:3]][8*b+:8] <= s_dmem_wdata[8*b+:8];
                w_addr <= w_addr + 64'd8;
                if (s_dmem_wlast) begin
                    writing       <= 1'b0;
                    s_dmem_bvalid <= 1'b1;
                end
            end
            if (s_dmem_bvalid && s_dmem_bready) s_dmem_bvalid <= 1'b0;
        end
    end

    // The processor never writes through its program port.
    assign s_imem_awready = 1'b0;
    assign s_imem_wready  = 1'b0;
    assign s_imem_bvalid  = 1'b0;
    assign s_imem_bid     = 4'd0;
    assign s_imem_bresp   = 2'b00;
    logic unused;
    assign unused = &{1'b0, s_imem_awvalid, s_imem_awid, s_imem_awaddr, s_imem_awlen, s_imem_wvalid,
                      s_imem_wdata, s_imem_wstrb, s_imem_wlast, s_imem_bready, s_dmem_awlen};
endmodule
