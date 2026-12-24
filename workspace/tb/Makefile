SIM ?= verilator
TOPLEVEL_LANG ?= verilog

EXTRA_ARGS += --assert --sv --timing -Wall --trace --trace-fst --trace-structs
ifeq ($(RTL_COVERAGE),1)
    EXTRA_ARGS += --coverage
endif

# Hand-written SystemVerilog and Verilog, and bsc's output (rtl_gen/, from bsc_compile).
# verilator_sim checks these files first and then passes the exact list and the include
# directories on make's command line, which replaces these lines; they are for a run by hand.
rtl_files = $(addprefix $(CURDIR)/,$(sort $(shell find -H ../rtl -mindepth 1 -name '.*' -prune -o -name '*.$(1)' -print)))
VERILOG_SOURCES += $(call rtl_files,sv) $(call rtl_files,v) $(wildcard $(CURDIR)/../rtl_gen/*.v)
VERILOG_INCLUDE_DIRS += $(CURDIR)/../rtl $(CURDIR)/..
# bsc's library modules (FIFO2, RegN, ...); verilator_sim passes the directory.
ifneq ($(BSC_VERILOG_LIB),)
    EXTRA_ARGS += -y $(BSC_VERILOG_LIB)
endif
TOPLEVEL = soc_top
MODULE = test_soc

include $(shell cocotb-config --makefiles)/Makefile.sim
