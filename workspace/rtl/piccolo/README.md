# Piccolo

The processor core of [Piccolo](https://github.com/bluespec/Piccolo) by Bluespec, Inc., under the Apache License 2.0
(`LICENSE`). Commit `8a80b63af7e0036833836c91fc95f18f74c5fafa`, folder
`builds/RV32ACIMU_Piccolo_verilator/Verilog_RTL`: RV32IMAC with machine and user mode.

These files are not written by hand: `bsc` made them from Piccolo's Bluespec source (`src_Core/`), so their signal names
are long. Three lines were added to each file, two at the top and one at the end. They switch Verilator's warnings and
the code coverage off for it.

To change what the processor runs, edit the programs in `tb/test_soc.py`. To change what is around it, edit
`rtl/axi_ram.sv`, `rtl/piccolo_cpu.sv` or the spec. The agent can edit the files in this folder too, as an experiment,
except `mkCPU.v`, which is over its limit of 256 KB for writing. Piccolo's real source is the Bluespec code, which is not
here.

| File | What it is |
| --- | --- |
| `mkCPU.v` | The pipeline: 3 stages, the instruction decoder, traps and interrupts |
| `mkNear_Mem.v`, `mkMMU_Cache.v` | The instruction and the data cache, 4 KB each, and their AXI4 buses |
| `mkRISCV_MBox.v` | Multiplication and division |
| `mkGPR_RegFile.v` | The 32 registers |
| `mkCSR_RegFile.v`, `mkCSR_MIE.v`, `mkCSR_MIP.v` | The control and status registers |
| `mkSoC_Map.v` | The address map: where the program starts, and which addresses are cached |
