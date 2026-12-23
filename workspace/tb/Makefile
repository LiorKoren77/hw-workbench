SIM ?= verilator
TOPLEVEL_LANG ?= verilog

EXTRA_ARGS += --sv --timing -Wall --trace --trace-fst --trace-structs
ifeq ($(RTL_COVERAGE),1)
    EXTRA_ARGS += --coverage
endif

# Hand-written SystemVerilog and Verilog, and bsc's output (rtl_gen/, from bsc_compile).
# verilator_sim checks these same files before the build: keep the two lists in step.
VERILOG_SOURCES += $(wildcard $(CURDIR)/../rtl/*.sv $(CURDIR)/../rtl/*.v $(CURDIR)/../rtl_gen/*.v)
# bsc's library modules (FIFO2, RegN, ...); verilator_sim passes the directory.
ifneq ($(BSC_VERILOG_LIB),)
    EXTRA_ARGS += -y $(BSC_VERILOG_LIB)
endif
TOPLEVEL = soc_top
MODULE = test_soc

include $(shell cocotb-config --makefiles)/Makefile.sim
