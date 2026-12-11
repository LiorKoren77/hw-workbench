SIM ?= verilator
TOPLEVEL_LANG ?= verilog

EXTRA_ARGS += --sv --timing -Wall --trace --trace-fst --trace-structs
ifeq ($(RTL_COVERAGE),1)
    EXTRA_ARGS += --coverage
endif

VERILOG_SOURCES += $(wildcard $(CURDIR)/../rtl/*.sv)
TOPLEVEL = soc_top
MODULE = test_soc

include $(shell cocotb-config --makefiles)/Makefile.sim
