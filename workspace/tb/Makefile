SIM ?= verilator
TOPLEVEL_LANG ?= verilog

EXTRA_ARGS += --assert --sv --timing -Wall --trace --trace-fst --trace-structs
ifeq ($(RTL_COVERAGE),1)
    EXTRA_ARGS += --coverage
endif

# Hand-written SystemVerilog and Verilog, and bsc's output (rtl_gen/, from bsc_compile).
# verilator_sim checks these files first and then passes the exact list on make's command
# line (VERILOG_SOURCES=...), which replaces this line; it is here for a run by hand.
VERILOG_SOURCES += $(wildcard $(CURDIR)/../rtl/*.sv $(CURDIR)/../rtl/*.v $(CURDIR)/../rtl_gen/*.v)
# bsc's library modules (FIFO2, RegN, ...); verilator_sim passes the directory.
ifneq ($(BSC_VERILOG_LIB),)
    EXTRA_ARGS += -y $(BSC_VERILOG_LIB)
endif
TOPLEVEL = soc_top
MODULE = test_soc

include $(shell cocotb-config --makefiles)/Makefile.sim
