"""Which .bs files the Verilog in rtl_gen/ was compiled from (app.services.bsc_sources)."""

import pytest

from app.agent.tools import build_tool_specs
from app.registry import registry
from app.services.bsc_sources import check, record

TOP = "package Top where\nimport Lib\nmkTop :: Module Empty\nmkTop = module {}\nmkTwo :: Module Empty\nmkTwo = mkTop\n"
LIB = "package Lib where\nx = 1\n"


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "bh").mkdir()
    (tmp_path / "rtl_gen").mkdir()
    for name, text in (("Top", TOP), ("Lib", LIB), ("Alone", "package Alone where\n")):
        (tmp_path / f"bh/{name}.bs").write_text(text)
    return tmp_path


def compile_(ws, *modules, file="bh/Top.bs", packages=("Top", "Lib")):
    """What bsc_compile does once bsc has written these modules."""
    for m in modules:
        (ws / f"rtl_gen/{m}.v").write_text(f"module {m}; endmodule // {(ws / file).read_text()!r}\n")
    return record(ws, file, ws / "bh", set(packages), list(modules))


def test_a_file_is_out_of_date_when_a_source_it_read_has_changed(ws):
    compile_(ws, "mkTop")
    gen = ["rtl/other.sv", "rtl_gen/mkTop.v"]
    fresh = check(ws, gen)
    assert not fresh.outdated and not fresh.unknown and fresh.refusal() == "" and fresh.notes() == []

    (ws / "bh/Alone.bs").write_text("package Alone where\ny = 2\n")  # not imported
    assert not check(ws, gen).outdated

    (ws / "bh/Lib.bs").write_text(LIB.replace("1", "2"))  # imported
    fresh = check(ws, gen)
    assert fresh.outdated == {"rtl_gen/mkTop.v": "bh/Lib.bs has changed"}
    assert "rtl_gen/mkTop.v is out of date (bh/Lib.bs has changed)" in fresh.refusal()
    assert "file: bh/Top.bs" in fresh.refusal()

    (ws / "bh/Lib.bs").write_text(LIB)  # taken back: contents count, not times
    assert not check(ws, gen).outdated
    (ws / "bh/Lib.bs").unlink()
    fresh = check(ws, gen)
    assert fresh.outdated == {"rtl_gen/mkTop.v": "bh/Lib.bs is gone"} and "file: bh/Top.bs" in fresh.refusal()
    (ws / "bh/Top.bs").unlink()  # nothing left to compile
    refusal = check(ws, gen).refusal()
    assert "bsc_compile" not in refusal and "delete rtl_gen/mkTop.v" in refusal


def test_files_without_a_usable_record_are_only_noted(ws):
    (ws / "rtl_gen/mkOld.v").write_text("module mkOld; endmodule\n")  # from before the record
    compile_(ws, "mkTop")
    fresh = check(ws, ["rtl_gen/mkOld.v", "rtl_gen/mkTop.v"])
    assert fresh.unknown == ["rtl_gen/mkOld.v"] and fresh.refusal() == "" and "mkOld.v" in fresh.notes()[0]

    (ws / "bh/Top.bs").write_text(TOP + "-- new\n")
    (ws / "rtl_gen/mkTop.v").write_text("module mkTop; wire by_hand; endmodule\n")
    assert check(ws, ["rtl_gen/mkTop.v"]).unknown == ["rtl_gen/mkTop.v"]

    for damaged in ("{", "[]", '[{"file": 1}]', "\x00"):
        (ws / "rtl_gen/.sources.json").write_text(damaged)
        assert check(ws, ["rtl_gen/mkTop.v"]).unknown == ["rtl_gen/mkTop.v"]
    (ws / "rtl_gen/.sources.json").unlink()
    (ws / "rtl_gen/.sources.json").symlink_to("/etc/passwd")
    assert check(ws, ["rtl_gen/mkTop.v"]).unknown == ["rtl_gen/mkTop.v"]


def test_a_module_that_is_no_longer_in_the_source_is_removed(ws):
    compile_(ws, "mkTop", "mkTwo")
    compile_(ws, "mkElse", file="bh/Alone.bs", packages=["Alone"])
    (ws / "bh/Top.bs").write_text(TOP.replace("mkTwo", "mkNew"))
    assert compile_(ws, "mkTop", "mkNew") == (["rtl_gen/mkTwo.v"], [])
    assert sorted(p.name for p in (ws / "rtl_gen").glob("*.v")) == ["mkElse.v", "mkNew.v", "mkTop.v"]
    fresh = check(ws, [f"rtl_gen/{m}.v" for m in ("mkElse", "mkNew", "mkTop")])
    assert not fresh.outdated and not fresh.unknown

    # Not one that was changed by hand.
    (ws / "rtl_gen/mkNew.v").write_text("module mkNew; wire by_hand; endmodule\n")
    (ws / "bh/Top.bs").write_text(TOP.replace("mkTwo", "mkOther"))
    assert compile_(ws, "mkTop") == ([], [])
    assert (ws / "rtl_gen/mkNew.v").exists()


@pytest.mark.parametrize("text, named", [
    ("-- mkTwo is mkNew now", False),
    ("{-\nmkTwo is {- {-# verilog mkTwo #-} -}\nmkTwo -}", False),
    ('x = "mkTwo \\" mkTwo"\ny = \'"\'\nz = "mkTwo"', False),
    ("mkTwo' = 1; mkTwoMore = 2; my_mkTwo = 3", False),
    ("a = b --> mkTwo", True),  # an operator, not a comment
    ("package Top where { mkSub = 1; {-# verilog mkTwo #-}; mkTwo :: Module Empty }", True),
    ("  mkTwo = mkTop", True),
    ("a = ('\\'','\"'); mkTwo = mkTop; s = \"ok\"", True),
])
def test_a_module_is_removed_only_if_the_code_does_not_name_it(ws, text, named):
    compile_(ws, "mkTop", "mkTwo")
    (ws / "bh/Top.bs").write_text(text)
    removed, left = compile_(ws, "mkTop")
    assert (removed, left) == (([], ["rtl_gen/mkTwo.v"]) if named else (["rtl_gen/mkTwo.v"], []))
    assert (ws / "rtl_gen/mkTwo.v").exists() == named


def test_a_module_that_is_up_to_date_is_never_removed(ws):
    """Made with top=mkTwo, and the way it is written not recognised."""
    (ws / "bh/Top.bs").write_text("package Top where\n")
    compile_(ws, "mkTwo")
    assert compile_(ws, "mkTop") == ([], []) and (ws / "rtl_gen/mkTwo.v").exists()


def test_a_module_that_was_not_compiled_again_stays_and_is_out_of_date(ws):
    compile_(ws, "mkTop", "mkTwo")
    assert compile_(ws, "mkTop") == ([], [])  # nothing changed: mkTwo.v is as good as before
    (ws / "bh/Top.bs").write_text(TOP + "-- new\n")
    assert compile_(ws, "mkTop") == ([], ["rtl_gen/mkTwo.v"])
    assert list(check(ws, ["rtl_gen/mkTop.v", "rtl_gen/mkTwo.v"]).outdated) == ["rtl_gen/mkTwo.v"]
    # Also after a compile that made no Verilog at all.
    assert record(ws, "bh/Top.bs", ws / "bh", {"Top", "Lib"}, []) == ([], ["rtl_gen/mkTwo.v"])


def test_the_agent_is_not_offered_the_option_that_forces_a_run():
    schemas = {s.name: s.json_schema["properties"] for s in build_tool_specs(registry)}
    shown_to_the_user = {t["tool_id"]: t["params_schema"]["properties"] for t in registry.list_tools()}
    for tool in ("verilator_sim", "formal_check"):
        assert "allow_outdated" not in schemas[tool] and "allow_outdated" in shown_to_the_user[tool]
    assert "tb_dir" in schemas["verilator_sim"] and "files" in schemas["formal_check"]
