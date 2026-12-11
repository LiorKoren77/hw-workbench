"""What the AI agent is allowed to do. Checked by the tool layer before anything runs.

The model's tool calls are untrusted: a prompt injection hidden in a workspace file or a
tool log can steer them. These rules hold whatever the model asks for:

- Only the tools named here exist for the agent (no shell, no web access).
- Hidden paths (.git, .env, ...) are never read.
- Files the agent writes are scanned before they reach disk. A cocotb test runs as Python
  on this machine when verilator_sim starts, and Verilator runs ``$system`` calls in RTL,
  so writes that could run commands, open host files or reach the network are refused.

The scan is a guard rail, not a sandbox: the hard network block is
``app.services.sandbox.without_network`` around every simulation.
"""

import ast
import re
from pathlib import PurePosixPath

# EDA adapters the agent may call (each must also be enabled in tools.yaml).
AGENT_EDA_TOOLS = frozenset({"soc_generator", "verilator_lint", "verilator_sim"})


class PolicyError(PermissionError):
    """The agent asked for something it is not allowed to do."""


# ---------------- reads ----------------

def check_readable(rel_path: str) -> None:
    """Refuse hidden files and folders (.git, .env, ...): they can hold credentials."""
    parts = PurePosixPath(rel_path.replace("\\", "/")).parts
    if any(part.startswith(".") and part not in {".", ".."} for part in parts):
        raise PolicyError(f"Hidden paths are off-limits to the agent: {rel_path}")


# ---------------- writes: Python (cocotb tests) ----------------

# Top-level modules a cocotb testbench may import.
_ALLOWED_IMPORTS = frozenset({
    "cocotb", "cocotb_bus", "cocotb_coverage",
    "abc", "bisect", "collections", "copy", "dataclasses", "decimal", "enum", "fractions",
    "functools", "heapq", "itertools", "logging", "math", "numbers", "operator", "random",
    "re", "statistics", "string", "struct", "textwrap", "typing",
})
# Builtins that run code, touch files or reach into the interpreter.
_FORBIDDEN_CALLS = frozenset({
    "__import__", "breakpoint", "compile", "delattr", "eval", "exec", "globals",
    "input", "locals", "open", "setattr", "vars",
})
# Names that lead from an allowed module to os/sys or to host files
# (e.g. logging.os.system, logging.FileHandler("/home/...")).
_FORBIDDEN_ATTRS = frozenset({
    "FileHandler", "basicConfig", "builtins", "config", "ctypes", "handlers", "http",
    "importlib", "io", "os", "pathlib", "shutil", "socket", "subprocess", "sys", "urllib",
})
# Handle attributes cocotb tests commonly use despite the leading underscore.
_ALLOWED_PRIVATE = frozenset({"_log", "_name", "_path", "_id"})
_ALLOWED_DUNDERS = frozenset({"__init__", "__name__", "__doc__", "__eq__", "__repr__", "__str__"})


def _import_roots(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.ImportFrom):
        return ["." if node.level else (node.module or "").split(".")[0]]
    return [alias.name.split(".")[0] for alias in node.names]


def _forbidden_member(name: str) -> bool:
    if name in _ALLOWED_DUNDERS or name in _ALLOWED_PRIVATE:
        return False
    return name in _FORBIDDEN_ATTRS or name.startswith("_") or name == "*"


def _import_violation(node: ast.Import | ast.ImportFrom) -> str | None:
    bad = [root for root in _import_roots(node) if root not in _ALLOWED_IMPORTS]
    if isinstance(node, ast.ImportFrom):
        bad += [alias.name for alias in node.names if _forbidden_member(alias.name)]
    return f"import of {', '.join(bad)}" if bad else None


def _getattr_violation(node: ast.Call) -> str | None:
    """getattr(dut, sig) is common in cocotb; anything else could reach dunders."""
    ok = len(node.args) == 2 and not node.keywords and isinstance(node.args[0], ast.Name)
    return None if ok else "getattr() other than getattr(name, attribute)"


def _python_violation(node: ast.AST) -> str | None:
    """Why this AST node is not allowed in an agent-written testbench, or None."""
    if isinstance(node, ast.Import | ast.ImportFrom):
        return _import_violation(node)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        return _getattr_violation(node)
    if isinstance(node, ast.Name) and node.id in _FORBIDDEN_CALLS:
        return f"use of {node.id}()"
    if isinstance(node, ast.Name) and node.id.startswith("__") and node.id not in _ALLOWED_DUNDERS:
        return f"name {node.id}"
    if isinstance(node, ast.Attribute) and _forbidden_member(node.attr):
        return f"attribute {node.attr}"
    if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
        text = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
        return "string containing '__'" if "__" in text else None
    return None


def check_python_source(rel_path: str, source: str) -> None:
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        raise PolicyError(f"{rel_path}: Python syntax error at line {exc.lineno}: {exc.msg}") from exc
    problems = [
        f"line {node.lineno}: {why}"
        for node in ast.walk(tree)
        if (why := _python_violation(node))
    ]
    if problems:
        raise PolicyError(
            f"{rel_path}: refused for safety ({'; '.join(problems[:5])}). Testbenches may import "
            f"only {', '.join(sorted(_ALLOWED_IMPORTS))}, and may not open files or run code."
        )


# ---------------- writes: SystemVerilog / Verilog ----------------

_HDL_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\$system\b"), "$system runs shell commands"),
    (re.compile(r"\$(fopen|fdisplay|fwrite|fstrobe|fmonitor)\b"), "file I/O system tasks"),
    (re.compile(r"\b(import|export)\s+\"DPI"), "DPI-C imports run native code"),
    (re.compile(r"`include\s+\"(/|[^\"]*\.\.)"), "includes from outside the workspace"),
    (re.compile(r"\$(readmem|writemem)[bh]\s*\(\s*\"(/|[^\"]*\.\.)"), "memory files outside the workspace"),
]


def check_hdl_source(rel_path: str, source: str) -> None:
    problems = [why for pattern, why in _HDL_RULES if pattern.search(source)]
    if problems:
        raise PolicyError(f"{rel_path}: refused for safety ({'; '.join(problems)}).")


# ---------------- writes: dispatch by file type ----------------

_CONTENT_CHECKS = {
    ".py": check_python_source,
    ".sv": check_hdl_source,
    ".svh": check_hdl_source,
    ".v": check_hdl_source,
    ".vh": check_hdl_source,
}


def check_write(rel_path: str, content: str) -> None:
    """Raise PolicyError if the agent may not write content to rel_path."""
    check_readable(rel_path)
    check = _CONTENT_CHECKS.get(PurePosixPath(rel_path).suffix.lower())
    if check:
        check(rel_path, content)
