/* verilator lint_off UNUSED */
module cpu_stub (
    input  logic        clk,
    input  logic        rst_n,
    output logic        m_axi_awvalid,
    input  logic        m_axi_awready,
    output logic [31:0] m_axi_awaddr,
    output logic        m_axi_wvalid,
    input  logic        m_axi_wready,
    output logic [31:0] m_axi_wdata,
    input  logic        m_axi_bvalid,
    output logic        m_axi_bready,
    output logic        m_axi_arvalid,
    input  logic        m_axi_arready,
    output logic [31:0] m_axi_araddr,
    input  logic        m_axi_rvalid,
    output logic        m_axi_rready,
    input  logic [31:0] m_axi_rdata,
    output logic [3:0]  m_axi_wstrb,
    input  logic [1:0]  m_axi_bresp,
    input  logic [1:0]  m_axi_rresp
);
    // Minimal AXI4-lite master: after reset it issues back-to-back
    // write-then-read transactions to the RAM window (base 0x0000_0000).
    // Write address/data are driven together; the next address is txn_cnt*4.
    localparam logic [2:0] ST_IDLE  = 3'd0;  // one cycle after reset
    localparam logic [2:0] ST_WRITE = 3'd1;  // AW and W outstanding
    localparam logic [2:0] ST_WRESP = 3'd2;  // wait for B
    localparam logic [2:0] ST_READ  = 3'd3;  // AR outstanding
    localparam logic [2:0] ST_RRESP = 3'd4;  // wait for R

    logic [2:0] state;
    logic [7:0] txn_cnt;
    logic       aw_fin;
    logic       w_fin;

    // A channel is finished once it is not valid, or is accepted this edge.
    assign aw_fin = !m_axi_awvalid || m_axi_awready;
    assign w_fin  = !m_axi_wvalid  || m_axi_wready;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state         <= ST_IDLE;
            txn_cnt       <= 8'd0;
            m_axi_awvalid <= 1'b0;
            m_axi_awaddr  <= 32'd0;
            m_axi_wvalid  <= 1'b0;
            m_axi_wdata   <= 32'd0;
            m_axi_arvalid <= 1'b0;
            m_axi_araddr  <= 32'd0;
        end else begin
            case (state)
                ST_IDLE: begin
                    m_axi_awvalid <= 1'b1;
                    m_axi_awaddr  <= {22'd0, txn_cnt, 2'b00};
                    m_axi_wvalid  <= 1'b1;
                    m_axi_wdata   <= 32'hC0DE_0000 | {24'd0, txn_cnt};
                    state         <= ST_WRITE;  // NOTE: text was a stray '#' comment; now a valid comment
                end
                ST_WRITE: begin
                    if (m_axi_awvalid && m_axi_awready) m_axi_awvalid <= 1'b0;
                    if (m_axi_wvalid && m_axi_wready)   m_axi_wvalid  <= 1'b0;
                    if (aw_fin && w_fin) state <= ST_WRESP;
                end
                ST_WRESP: begin
                    if (m_axi_bvalid && m_axi_bready) begin
                        m_axi_arvalid <= 1'b1;
                        m_axi_araddr  <= {22'd0, txn_cnt, 2'b00};
                        state         <= ST_READ;
                    end
                end
                ST_READ: begin
                    if (m_axi_arvalid && m_axi_arready) begin
                        m_axi_arvalid <= 1'b0;
                        state         <= ST_RRESP;
                    end
                end
                ST_RRESP: begin
                    if (m_axi_rvalid && m_axi_rready) begin
                        txn_cnt       <= txn_cnt + 8'd1;
                        m_axi_awvalid <= 1'b1;
                        m_axi_awaddr  <= {22'd0, txn_cnt + 8'd1, 2'b00};
                        m_axi_wvalid  <= 1'b1;
                        m_axi_wdata   <= 32'hC0DE_0000 | {24'd0, txn_cnt + 8'd1};
                        state         <= ST_WRITE;
                    end
                end
                default: state <= ST_IDLE;
            endcase
        end
    end
    assign m_axi_bready = 1'b1;
    assign m_axi_rready = 1'b1;
    assign m_axi_wstrb  = 4'b1111;
endmodule
/* verilator lint_on UNUSED */
