"""Known problems in the simulation and in the checks on written files, not fixed yet.

Each test describes the behaviour we want, so it fails today. It is skipped until its
problem is fixed: remove the skip mark together with the fix.
"""


import pytest

from app.agent.policy import PolicyError, check_hdl_source, check_python_source

# ---------------- A2-2: parameterised $readmem/$dumpfile file names ----------------

@pytest.mark.skip(reason="A2-2: not fixed yet")
def test_a2_2_parameterised_readmem_path_is_allowed():
    """A memory initialised from a parameter is a standard, safe pattern; Verilator
    elaborates the parameter to a constant, so the sim-time guard sees the real path and
    can judge it. The write check should defer to the guard for a non-literal argument,
    not refuse the design outright. A literal path outside the workspace must still be
    refused, so the fix stays a narrow one."""
    param_rom = (
        'module rom #(parameter INIT = "rom.hex") (input logic clk, output logic [7:0] q);\n'
        "  logic [7:0] mem [0:3];\n"
        "  initial $readmemh(INIT, mem);\n"
        "  always_ff @(posedge clk) q <= mem[0];\n"
        "endmodule\n"
    )
    # This must still be refused (a literal absolute path), to pin the narrow fix.
    with pytest.raises(PolicyError):
        check_hdl_source("rtl/rom.sv", param_rom.replace("INIT, mem", '"/etc/passwd", mem'))

    # This is the false refusal the finding is about.
    check_hdl_source("rtl/rom.sv", param_rom)


# ---------------- A2-3: `from __future__ import annotations` ----------------

@pytest.mark.skip(reason="A2-3: not fixed yet")
def test_a2_3_future_annotations_import_is_allowed():
    """`from __future__ import annotations` is a safe, common companion to the typing and
    dataclasses imports the policy already allows; a typed cocotb testbench should be able
    to use it."""
    src = (
        "from __future__ import annotations\n"
        "import dataclasses\n"
        "@dataclasses.dataclass\n"
        "class Txn:\n"
        "    addr: int\n"
    )
    check_python_source("tb/test_x.py", src)
