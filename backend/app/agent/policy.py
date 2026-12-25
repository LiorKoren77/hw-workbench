"""What the AI agent is allowed to do. Checked by the tool layer before anything runs.

The model's tool calls are untrusted: a prompt injection hidden in a workspace file or a
tool log can steer them. These rules hold whatever the model asks for:

- Only the tools named here exist for the agent (no shell, no web access).
- Hidden paths (.git, .env, ...) are never read.
- Files the agent writes are scanned before they reach disk. A cocotb test runs as Python
  on this machine when verilator_sim starts, and Verilator runs ``$system`` calls in RTL,
  so writes that could run commands, open host files or reach the network are refused.

The scan is a guard rail, not a sandbox. Every simulation runs without a network
(``app.services.sandbox.without_network``) and reaches only its own files
(``app.services.testbench``), and there the Python files are checked again.
"""

import ast
import re
from pathlib import PurePosixPath

# EDA adapters the agent may call (each must also be enabled in tools.yaml).
AGENT_EDA_TOOLS = frozenset({"bsc_compile", "formal_check", "soc_generator", "verilator_lint", "verilator_sim"})


class PolicyError(PermissionError):
    """The agent asked for something it is not allowed to do."""


# ---------------- reads ----------------

def check_readable(rel_path: str) -> None:
    """Refuse hidden files and folders (.git, .env, ...): they can hold credentials."""
    parts = PurePosixPath(rel_path.replace("\\", "/")).parts
    if any(part.startswith(".") and part not in {".", ".."} for part in parts):
        raise PolicyError(f"Hidden paths are off-limits to the agent: {rel_path}")


# ---------------- writes: Python (cocotb tests) ----------------
#
# Threat model. The file is written by an untrusted model and later run as ordinary
# Python inside the simulator. The way out of an "import only these modules" rule is
# Python's object graph: from any object, dunder attributes (__globals__, __builtins__,
# __subclasses__, ...) or interpreter internals (frames, code objects) lead to
# __import__ and so to os/sys. Strings can be computed at run time in endless ways
# ("_" + "_", chr(95), bytes.decode, f-strings, %-formatting, ...), so the check does
# not try to spot dunder-looking *strings*; it closes the *sinks* that turn a string
# into an attribute lookup:
#   - attribute syntax (x.attr, match-case keyword patterns): names are checked;
#   - getattr(): the name must be a string literal, or a loop variable that only ever
#     takes values from a literal tuple/list of plain names; getattr itself may not
#     be passed around as a value (functools.partial(getattr, ...), reduce, map, ...);
#   - operator.attrgetter/methodcaller, string.Formatter, logging.Formatter and
#     str.format on a non-literal format string (format fields do attribute lookups);
#   - typing.get_type_hints/ForwardRef/functools.singledispatch, which eval strings.
# Allowed modules also hold references to other modules (logging.traceback ->
# linecache reads host files, typing.types.FunctionType builds functions from code
# objects, cocotb.regression.import_module is importlib's). Those attribute names are
# refused whatever the receiver, so aliasing a module to a variable does not help.
# tests/test_policy.py walks the installed modules to keep that list complete.
#
# This remains a denylist over a very dynamic language. The real boundary is the
# sandbox the simulation runs in (no network, and no file but its own copy of the testbench).

# Top-level modules a cocotb testbench may import.
_ALLOWED_IMPORTS = frozenset({
    "__future__",  # compiler flags only
    "cocotb", "cocotb_bus",
    "abc", "bisect", "collections", "copy", "dataclasses", "decimal", "enum", "fractions",
    "functools", "heapq", "itertools", "logging", "math", "numbers", "operator", "random",
    "re", "statistics", "string", "struct", "textwrap", "typing",
})
# Builtins that run code, touch files or reach into the interpreter.
_FORBIDDEN_CALLS = frozenset({
    "__import__", "breakpoint", "compile", "delattr", "eval", "exec", "globals", "help",
    "input", "locals", "open", "setattr", "vars",
})
# Attribute / imported names refused on any object:
_FORBIDDEN_ATTRS = frozenset({
    # host files, processes, interpreter (e.g. logging.os.system, logging.FileHandler)
    "FileHandler", "basicConfig", "builtins", "config", "ctypes", "handlers", "http",
    "importlib", "import_module", "io", "os", "pathlib", "shutil", "socket", "subprocess",
    "sys", "urllib",
    # other modules reachable from the allowed ones (see the threat model above)
    "asyncio", "atexit", "bdb", "bltns", "cProfile", "codecs", "contextlib", "copyreg",
    "hashlib", "inspect", "keyword", "linecache", "pdb", "pickle", "pstats", "pytest",
    "reprlib", "threading", "tokenize", "traceback", "types", "warnings", "weakref",
    # frames and code objects (coroutines are everywhere in cocotb: coro.cr_frame.f_globals)
    "ag_code", "ag_frame", "co_code", "cr_code", "cr_frame", "f_back", "f_builtins",
    "f_code", "f_globals", "f_locals", "func_code", "func_globals", "gi_code", "gi_frame",
    "tb_frame", "tb_next",
    # turn a computed string into an attribute lookup or an eval
    "attrgetter", "methodcaller", "Formatter", "StrFormatStyle", "format_map", "get_field",
    "vformat", "ForwardRef", "evaluate_forward_ref", "get_annotations", "get_type_hints",
    "singledispatch", "singledispatchmethod",
})
# A forbidden name that is fine on one specific, never-rebound import: cocotb.types.
_ALLOWED_MODULE_MEMBERS = frozenset({("cocotb", "types")})
# Handle attributes cocotb tests commonly use despite the leading underscore.
_ALLOWED_PRIVATE = frozenset({"_log", "_name", "_path", "_id"})
_ALLOWED_DUNDERS = frozenset({"__init__", "__name__", "__doc__", "__eq__", "__repr__", "__str__"})

_GETATTR_HINT = (
    "getattr() needs a literal attribute name, or a loop variable over a literal tuple "
    "of names, e.g. `for sig in (\"a\", \"b\"): getattr(dut, sig)`; for a computed signal "
    "name use dut[name]"
)


def _forbidden_member(name: str) -> bool:
    if name in _ALLOWED_DUNDERS or name in _ALLOWED_PRIVATE:
        return False
    return name in _FORBIDDEN_ATTRS or name.startswith("_") or name == "*"


def _safe_attr_literal(value: object) -> bool:
    return isinstance(value, str) and value.isidentifier() and not _forbidden_member(value)


class _Bindings:
    """Every way each name is bound anywhere in the module (scopes merged, conservatively).

    Used to prove two things: a name is only ever the module bound by `import cocotb`,
    or a name is only ever a loop variable over a literal tuple/list of safe names.
    """

    def __init__(self, tree: ast.AST) -> None:
        self.kinds: dict[str, set[str]] = {}
        safe_loop_targets: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
                literal = isinstance(node.iter, ast.Tuple | ast.List | ast.Set) and all(
                    isinstance(e, ast.Constant) and _safe_attr_literal(e.value) for e in node.iter.elts
                )
                if literal and isinstance(node.target, ast.Name):
                    safe_loop_targets.add(id(node.target))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                self._add(node.id, "loop" if id(node) in safe_loop_targets else "other")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    self._add(alias.asname or root, f"import:{root}" if not alias.asname else "other")
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    self._add(alias.asname or alias.name, "other")
            elif isinstance(node, ast.arg):
                self._add(node.arg, "other")
            elif isinstance(node, ast.Global | ast.Nonlocal):
                for name in node.names:
                    self._add(name, "other")
            elif not isinstance(node, ast.alias):
                for field in ("name", "rest"):  # def/class, except-as, match-as/star/mapping, type params
                    value = getattr(node, field, None)
                    if isinstance(value, str):
                        self._add(value, "other")

    def _add(self, name: str, kind: str) -> None:
        self.kinds.setdefault(name, set()).add(kind)

    def is_module(self, name: str, module: str) -> bool:
        return self.kinds.get(name) == {f"import:{module}"}

    def is_safe_loop_var(self, name: str) -> bool:
        return self.kinds.get(name) == {"loop"}


def _module_path_violation(dotted: str) -> str | None:
    """`a.b.c` may be imported if a is allowed and no later part is forbidden
    (so not logging.handlers, logging.config, cocotb._init, ...)."""
    root, *rest = dotted.split(".")
    if root not in _ALLOWED_IMPORTS:
        return dotted
    for i, part in enumerate(rest):
        if _forbidden_member(part) and not (i == 0 and (root, part) in _ALLOWED_MODULE_MEMBERS):
            return dotted
    return None


def _import_violation(node: ast.Import | ast.ImportFrom) -> str | None:
    if isinstance(node, ast.ImportFrom):
        if node.level or not node.module:
            return "relative import"
        bad = [why] if (why := _module_path_violation(node.module)) else []
        bad += [
            f"{node.module}.{alias.name}" for alias in node.names
            if _module_path_violation(f"{node.module}.{alias.name}")
        ]
    else:
        bad = [alias.name for alias in node.names if _module_path_violation(alias.name)]
    return f"import of {', '.join(bad)}" if bad else None


def _attr_violation(attr: str, receiver: ast.expr, bindings: _Bindings) -> str | None:
    """Why `receiver.attr` is not allowed, or None."""
    if isinstance(receiver, ast.Name) and any(
        (receiver.id, attr) == pair and bindings.is_module(pair[0], pair[0]) for pair in _ALLOWED_MODULE_MEMBERS
    ):
        return None
    if _forbidden_member(attr):
        return f"attribute {attr}"
    if attr in {"format", "format_map"} and not isinstance(receiver, ast.Constant):
        return "str.format on a non-literal format string (use an f-string)"
    return None


def _getattr_violation(node: ast.Call, bindings: _Bindings) -> str | None:
    if len(node.args) not in (2, 3) or node.keywords:
        return "getattr() takes (object, name[, default])"
    obj, name = node.args[0], node.args[1]
    if isinstance(name, ast.Constant):
        if not isinstance(name.value, str) or not name.value.isidentifier():
            return f"getattr() with name {name.value!r}"
        why = _attr_violation(name.value, obj, bindings)
        return f"getattr(..., {name.value!r}): {why}" if why else None
    if isinstance(name, ast.Name) and bindings.is_safe_loop_var(name.id):
        return None
    return _GETATTR_HINT


def _python_violations(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, reason) for each construct not allowed in an agent-written testbench."""
    bindings = _Bindings(tree)
    getattr_funcs: set[int] = set()
    found: list[tuple[ast.AST, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            getattr_funcs.add(id(node.func))
            found.append((node, _getattr_violation(node, bindings)))
    for node in ast.walk(tree):
        why: str | None = None
        if isinstance(node, ast.Import | ast.ImportFrom):
            why = _import_violation(node)
        elif isinstance(node, ast.Name):
            if node.id == "getattr" and id(node) not in getattr_funcs:
                why = "getattr may only be called directly, not passed as a value"
            elif node.id in _FORBIDDEN_CALLS:
                why = f"use of {node.id}()"
            elif node.id.startswith("__") and node.id not in _ALLOWED_DUNDERS:
                why = f"name {node.id}"
        elif isinstance(node, ast.Attribute):
            why = _attr_violation(node.attr, node.value, bindings)
        elif isinstance(node, ast.MatchClass):
            bad = [attr for attr in node.kwd_attrs if _forbidden_member(attr)]
            why = f"match pattern on attribute {', '.join(bad)}" if bad else None
        elif isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
            text = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            why = "string containing '__'" if "__" in text else None
        found.append((node, why))
    return sorted(
        {(getattr(node, "lineno", 0), why) for node, why in found if why}
    )


def check_python_source(rel_path: str, source: str) -> None:
    try:
        # The bytes that go into the file: Python then follows an encoding line ("# coding: ...") as
        # it does when it imports the file. For a text it ignores that line, and sees other code.
        tree = ast.parse(source.encode("utf-8"), filename=rel_path)
        problems = [f"line {line}: {why}" for line, why in _python_violations(tree)]
    except (RecursionError, MemoryError) as exc:  # Python's parser raises either one
        raise PolicyError(f"{rel_path}: nested too deeply to be checked.") from exc
    except SyntaxError as exc:
        raise PolicyError(f"{rel_path}: Python syntax error at line {exc.lineno}: {exc.msg}") from exc
    if "\r" in source.replace("\r\n", "\n"):
        # Python ends a line there, and the tools that count lines for the agent do not.
        raise PolicyError(f"{rel_path}: a carriage return that is not part of a line end (\\r\\n): remove it.")
    if problems:
        raise PolicyError(
            f"{rel_path}: refused for safety ({'; '.join(problems[:5])}). Testbenches may import "
            f"only {', '.join(sorted(_ALLOWED_IMPORTS))}, may not open files or run code, and "
            "may not use dunder/private attributes or interpreter internals."
        )


# ---------------- writes: SystemVerilog / Verilog ----------------

# Verilator compiles the design to C++ and runs it natively, so anything that reaches
# C++, the shell or host files is refused. Comments are removed first (so
# `import /* x */ "DPI-C"` is seen as `import "DPI-C"`); string literals are kept.
# This scan is the fast first check on every write; before a simulation,
# app.services.hdl_guard checks the text and the parsed design that Verilator itself has.
# Preprocessor tricks that could assemble a forbidden token out of harmless pieces
# (token pasting ``, stringification `", a macro or line break right after `import`)
# are refused outright rather than expanded: being conservative here costs little,
# because synthesizable RTL and ordinary testbenches do not need them.
# System tasks that read or write host files or the environment, refused in .sv/.v and .bs alike.
_FILE_TASKS = (
    r"fopen|fclose|fdisplay\w*|fwrite\w*|fstrobe\w*|fmonitor\w*|fscanf|fgets|fgetc|ungetc"
    r"|fread|fflush|feof|ferror|fseek|ftell|frewind|getenv"
)
SAFE_PATH = r"\"(?![/~$])(?![^\"]*\.\.)[^\"`$%\\]*\""
# (pattern, reason, needs string literals): rules marked False run on the code with the
# contents of string literals blanked, so `$display("costs $5 // not a comment")` is fine. The
# others see the literals, but with each ` and $ in them as a % (no safe path has one of them), so
# the words these rules look for are not found in a message.
_HDL_RULES: list[tuple[re.Pattern[str], str, bool]] = [
    (re.compile(r"\$system\b"), "$system runs shell commands", False),
    (re.compile(r"\$c(?:pure)?\d*\b"), "$c/$cN inline C++ runs native code", False),
    (re.compile(r"`systemc_\w*"), "`systemc_* blocks inject C++ into the model", False),
    (re.compile(r"`pragma\b"), "`pragma lines (Verilator skips their text, also a /* or a quote)", False),
    (re.compile(r"\b(?:import|export)\s*[\"`),]"), "DPI imports/exports run native code", False),
    # Not as an argument: a message may be about a DPI.
    (re.compile(r"[^\s(,]\s*\"DPI(?:-C)?\""), "\"DPI-C\" (DPI imports run native code)", True),
    (re.compile(r"``|`\\`\"|`\""), "macro token pasting/stringification (`` and `\")", False),
    (re.compile(r"\$\s*`|`define\b[^\n]*\$(?![A-Za-z_])"),
     "a '$' that a macro could complete (write system task names out in full)", False),
    (re.compile(r"`define\b[^\n]*\b(?:import|export)\b"),
     "`define bodies containing import/export", False),
    (re.compile(r"\$(?:" + _FILE_TASKS + r")\b"), "file I/O / environment system tasks", False),
    (re.compile(r"`include\b(?!\s*" + SAFE_PATH + ")"),
     "`include other than a relative \"path\" inside the workspace", True),
    (re.compile(r"\$(?:writemem[bh]\b(?!\s*\(\s*" + SAFE_PATH + r")"
                r"|dumpfile\b(?!\s*\(\s*" + SAFE_PATH + r"\s*\)))"),
     "$writemem/$dumpfile need a relative \"path\" literal inside the workspace", True),
    # Its name may be a parameter: a simulation and Yosys run where only their own files can be read
    # (services/testbench.py, formal_check).
    (re.compile(r"\$readmem[bh]\b\s*\(\s*(?=[\"`])(?!" + SAFE_PATH + r")"),
     "$readmem needs a relative \"path\" inside the workspace, as a literal or in a parameter", True),
]
# Lexing must agree with Verilator about where comments, strings and identifiers start and
# end: if it does not, code can hide from the rules inside what the scan takes for a comment
# or a string. What is read differently by different tools is refused rather than interpreted:
# escaped identifiers (\\name, which may contain // " or /*), a // comment that ends in a
# backslash (is the next line a comment or code?), triple-quoted strings (new in SystemVerilog
# 2023), and the characters that Verilator (5.036) leaves out wherever they are, also in the
# middle of a word: carriage return, NUL, Ctrl-Z and the byte order mark. A carriage return that
# ends a line and a mark that starts the file are fine, and are left out here too. Of the mark
# (EF BB BF) it leaves out each byte: U+FEFB, U+FFFB and U+FFFF have no other bytes, and a single
# one, in a file that is not UTF-8, is a surrogate here (see hdl_guard, which reads the bytes).
_ESCAPED_IDENTIFIER = "escaped identifiers (\\name): write plain identifiers"
_COMMENT_CONTINUATION = "a // comment that ends in '\\' (the next line would be hidden from this check)"
_TRIPLE_QUOTE = "triple-quoted strings (\"\"\"): write ordinary strings"
_LEFT_OUT = re.compile("[\r\0\x1a\ufeff\ufefb\ufffb\uffff\udcef\udcbb\udcbf]")
_LEFT_OUT_PROBLEM = (
    "a carriage return in the middle of a line, a NUL, a Ctrl-Z, a byte order mark or another "
    "character of its bytes (Verilator joins the text around it): remove it"
)


def _lex_hdl(source: str, comment: str) -> tuple[str, str, list[str]]:
    """Remove comments in one left-to-right pass, the way the Verilog lexer does.

    Returns (code with string literals kept, but with ` and $ in them as %; code with string
    literals reduced to ""; problems). ``comment`` takes the place of each comment, also of many
    lines, and a space that of a backslash-newline outside a string: a `define goes on after both.
    """
    keep: list[str] = []
    blank: list[str] = []
    problems: list[str] = []
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        if c == '"':
            if source.startswith('"""', i):
                problems.append(_TRIPLE_QUOTE)
            j = i + 1
            while j < n and source[j] != '"' and source[j] != "\n":
                j += 2 if source[j] == "\\" else 1
            j = min(j, n)
            end = j + 1 if j < n and source[j] == '"' else j
            literal = source[i:end]
            # A string goes on after a backslash-newline.
            keep.append(literal.replace("\\\n", "").replace("`", "%").replace("$", "%"))
            blank.append('""')
            i = end
        elif source.startswith("//", i):
            j = source.find("\n", i)
            j = n if j < 0 else j
            if source[i:j].endswith("\\"):
                problems.append(_COMMENT_CONTINUATION)
            i = j
        elif source.startswith("/*", i):
            j = source.find("*/", i + 2)
            j = n if j < 0 else j + 2
            keep.append(comment)
            blank.append(comment)
            i = j
        elif c == "\\":
            if source.startswith("\n", i + 1):
                keep.append(" ")
                blank.append(" ")
                i += 2
            else:
                problems.append(_ESCAPED_IDENTIFIER)
                keep.append(c)
                blank.append(c)
                i += 1
        else:
            keep.append(c)
            blank.append(c)
            i += 1
    return "".join(keep), "".join(blank), list(dict.fromkeys(problems))


def check_hdl_source(rel_path: str, source: str) -> None:
    source = source.removeprefix("\ufeff").replace("\r\n", "\n")
    # Verilator reads the words around a comment as two. Words that are unsafe when they are
    # joined are refused too.
    kept, blanked, problems = _lex_hdl(source, " ")
    joined = _lex_hdl(source, "")
    if _LEFT_OUT.search(source):  # anywhere, also in a comment: it can hide the comment's end
        problems.append(_LEFT_OUT_PROBLEM)
    views = {True: (kept, joined[0]), False: (blanked, joined[1])}
    problems += [why for pattern, why, keep in _HDL_RULES if any(pattern.search(view) for view in views[keep])]
    if problems:
        raise PolicyError(f"{rel_path}: refused for safety ({'; '.join(problems)}).")


# ---------------- writes: Bluespec Haskell (.bs) ----------------

# bsc runs a .bs design as a program while it elaborates it, on this machine, before any
# Verilog exists, so the checks on generated Verilog come too late for what happens here.
# Two attacks were confirmed against bsc 2026.07.1 before this check existed:
#   - openFile/hPutStrLn wrote a host file during elaboration (the Prelude's file handles also
#     read files, and stdin/stdout/stderr are handles too);
#   - {-# properties m = { options = { "-verilog-filter", "sh" } } #-} made bsc run `sh` on
#     its output (options sets compiler flags per module).
# A third was confirmed in review: a `-- #-}` comment inside a pragma hid CLK = "<string>"
# from a regex, and bsc spliced that string into the generated Verilog as a port name.
# Also refused, from the BH reference guide rather than an attack: `foreign` (binds a name to
# a Verilog module or C function), `module verilog` (instantiates any Verilog module),
# `primitive` and prim* names (the compiler's internal primitives, primOpenFile among them),
# and $-tasks that open files, read the environment or run commands.
#
# How the scan avoids having to lex BH the way bsc does:
#   - Pragmas are allowlisted: every "{-#" in the file, wherever it is (code, comment or
#     string), must start one of the forms in _BH_PRAGMA, which hold no comments or strings.
#     Each match is anchored at its "{-#", so the check is linear in the file size.
#     A bad "{-#" is reported and the scan goes on, so a later problem is reported too.
#   - Everything else is matched as raw text, comments and strings included: a refused name
#     in a comment costs a rename. A name counts wherever it starts, also at the end of a
#     longer word (see _bh_word), unless a letter, digit or underscore follows it.
#   - bsc does not run the `define preprocessor on .bs files (checked), so no macro can
#     assemble a name from pieces, and BH has no eval or string-to-name lookup.
# Of bsc's library packages only Prelude and PrintType mention the Prelude's IO, and
# PrintType only names the Handle type (tests/test_policy.py checks this against the
# installed bsc, in CI too). The bsc_compile adapter runs this check again on every .bs bsc
# can import, then runs bsc with fixed flags and package path, a heap cap, no network and
# (Landlock) no host files beyond the toolchain and the design; its Verilog goes through
# check_hdl_source before it reaches rtl_gen/.


def _bh_word(alternatives: str) -> re.Pattern[str]:
    """A refused name, also inside a longer word on its left: no left boundary is checked,
    because bsc ends a number literal at the first letter that cannot belong to it, so
    "0xaopenFile" and "1_openFile" reach openFile (both confirmed). On the right, a letter,
    digit or underscore makes it another name."""
    return re.compile(r"(?:" + alternatives + r")(?![A-Za-z0-9_])")


_WS = r"[ \t\r\n]*"
_WS1 = r"[ \t\r\n]+"
_BH_ID = r"[A-Za-z_][A-Za-z0-9_']*"


def _bh_list(item: str) -> str:
    """Comma-separated items, possibly empty (a trailing comma is accepted; bsc then refuses it)."""
    return "(?:" + item + _WS + "," + _WS + ")*(?:" + item + _WS + ")?"


# Every list sits in braces: the "{" keeps the blanks before it apart from the blanks before
# "#-}", so a failing match stays linear. Only whole-interface properties are allowed (not
# method lists such as alwaysReady = { result }).
_BH_VERIPROPS = r"\{" + _WS + _bh_list("(?:noReady|alwaysEnabled)") + r"\}"
_BH_CGPROP = r"(?:verilog|synthesize|alwaysReady|noReady|alwaysEnabled|bitBlast|scanInsert" + _WS + "=" + _WS + r"[0-9]+)"
_BH_PRAGMA = re.compile(
    r"\{-#" + _WS + "(?:"
    + "verilog" + _WS1 + _BH_ID + "(?:" + _WS + _BH_VERIPROPS + ")?"
    + "|noinline(?:" + _WS1 + _BH_ID + ")+"
    + "|properties" + _WS1 + _BH_ID + _WS + "=" + _WS + r"\{" + _WS + _bh_list(_BH_CGPROP) + r"\}"
    + "|ASSERT" + _WS1 + "fire" + _WS1 + "when" + _WS1 + "enabled"
    + "|ASSERT" + _WS1 + "no" + _WS1 + "implicit" + _WS1 + "conditions"
    + ")" + _WS + r"#-\}"
)
_BH_PRAGMA_START = re.compile(r"\{-#")
_BH_BAD_PRAGMA = (
    "a {-# pragma other than verilog m [{ noReady, alwaysEnabled }], noinline, the two ASSERTs, "
    "or properties m = { verilog, synthesize, alwaysReady, noReady, alwaysEnabled, bitBlast, "
    "scanInsert = n }; nothing else may be inside, not even a comment or string (every '{-#' "
    "counts, also in comments and strings)"
)
_BH_IO_NAMES = (
    "openFile", "hClose", "hFlush", "hGetBuffering", "hSetBuffering", "hGetChar", "hGetLine",
    "hIsEOF", "hPutStr", "hPutStrLn", "stdin", "stdout", "stderr",
)
_BH_RULES: list[tuple[re.Pattern[str], str]] = [
    (_bh_word("|".join(_BH_IO_NAMES)),
     "file handles (openFile, hPutStr, stdout, ...) read and write host files during elaboration"),
    (_bh_word("foreign"), "foreign functions (bind to any Verilog module or C code)"),
    (_bh_word("verilog"),
     ("'verilog' outside an allowed {-# verilog ... #-} or {-# properties ... #-} pragma "
      "('module verilog' imports any Verilog module)")),
    (_bh_word(r"primitive|prim[A-Z][A-Za-z0-9_']*"),
     "compiler primitives ('primitive' and prim* names: rename a signal such as primAddr)"),
    # mkRegFileLoad "/etc/passwd" compiles to RegFileLoad #(.file("/etc/passwd")): a parameter,
    # not a $readmemh the Verilog checks would see (confirmed). The image also has no
    # file-loading Verilog modules (Dockerfile), so this is the first of two locks.
    # The gap may not cross another "mk", or a long run of "mk" without "Load" is quadratic.
    (re.compile(r"[mM]k(?:(?![mM]k)[A-Za-z0-9_'])*Load|[lL]oadFormat(?![A-Za-z0-9_])"),
     "memories loaded from a file (mk...Load, loadFormat): initialise them in the design"),
    (re.compile(
        r"\$(?:system|dumpfile|readmem\w*|writemem\w*|" + _FILE_TASKS + r")(?![A-Za-z0-9_])",
        re.ASCII,
    ), "$-tasks that open files, read the environment or run commands"),
]


def _bh_without_pragmas(source: str) -> tuple[str, list[str]]:
    """The source with each allowed pragma replaced by a space, and a problem if any '{-#'
    does not start one. A bad '{-#' stays in the text, so the rules still read what follows."""
    parts: list[str] = []
    pos = 0
    bad = False
    for start in _BH_PRAGMA_START.finditer(source):
        if start.start() < pos:
            continue
        pragma = _BH_PRAGMA.match(source, start.start())
        if not pragma:
            bad = True
            continue
        parts += [source[pos:start.start()], " "]
        pos = pragma.end()
    parts.append(source[pos:])
    return "".join(parts), [_BH_BAD_PRAGMA] if bad else []


def check_bh_source(rel_path: str, source: str) -> None:
    rest, problems = _bh_without_pragmas(source)
    problems += [why for pattern, why in _BH_RULES if pattern.search(rest)]
    if problems:
        raise PolicyError(
            f"{rel_path}: refused for safety ({'; '.join(problems)}). The check reads comments "
            "and strings too, and finds a refused name also at the end of a longer word: rename "
            "or reword anything it matched."
        )


# ---------------- writes: dispatch by file type ----------------

_CONTENT_CHECKS = {
    ".py": check_python_source,
    ".sv": check_hdl_source,
    ".svh": check_hdl_source,
    ".v": check_hdl_source,
    ".vh": check_hdl_source,
    ".bs": check_bh_source,
}


# Characters that change the order in which the text around them is shown ("Trojan Source"): with
# them, a comment can look like code to the one who reads it, or an active assertion be only a
# comment. The page shows them as marks (frontend/src/components/views/visibleText.ts, same list).
_REORDERING = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _check_reads_as_it_is(rel_path: str, content: str) -> None:
    if found := _REORDERING.search(rel_path):
        where = "its name"
    elif found := _REORDERING.search(content):
        where = f"line {content.count(chr(10), 0, found.start()) + 1}"
    else:
        return
    raise PolicyError(
        f"{rel_path!a}: refused for safety ({where} has the character U+{ord(found[0]):04X}, which changes the "
        "order in which the text around it is shown, so that it reads as something else than it is). Remove "
        "U+061C, U+200E, U+200F, U+202A to U+202E and U+2066 to U+2069."
    )


def check_write(rel_path: str, content: str) -> None:
    """Raise PolicyError if the agent may not write content to rel_path."""
    check_readable(rel_path)
    check = _CONTENT_CHECKS.get(PurePosixPath(rel_path).suffix.lower())
    # Whatever the file is called: a design can `include any name, and a proof has a .sby file.
    _check_reads_as_it_is(rel_path, content)
    if check:
        check(rel_path, content)
