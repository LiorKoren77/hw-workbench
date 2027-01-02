"""The cocotb tests in the text of a Python file: where each one is, and the change that adds,
replaces or deletes one by its name. Whoever asks for it needs no line numbers and no exact copy."""

import ast
import warnings

MAX_CHARS = 100_000  # parsing takes time and memory, and nothing else runs meanwhile
MAX_LISTED = 50


def _parse(source: str) -> ast.Module:
    if len(source) > MAX_CHARS:
        raise ValueError(f"it has over {MAX_CHARS:,} characters")
    if "\r" in source or "\f" in source:  # Python counts lines differently there
        raise ValueError("it has a carriage return or a form feed in a line")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"line {exc.lineno}: {exc.msg}") from exc
    except (RecursionError, MemoryError) as exc:  # Python's parser raises either one
        raise ValueError("it is nested too deeply") from exc


def _makes_a_test(decorator: ast.expr) -> bool:  # @cocotb.test() or @cocotb.test
    called = decorator.func if isinstance(decorator, ast.Call) else decorator
    return isinstance(called, ast.Attribute) and called.attr == "test" and isinstance(called.value, ast.Name) and called.value.id == "cocotb"


def _tests(tree: ast.Module) -> list[tuple[str, int, int]]:
    """(name, first line with the decorators, last line) of each test, in the file's order."""
    return [
        (node.name, min(d.lineno for d in node.decorator_list), node.end_lineno or node.lineno)
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(map(_makes_a_test, node.decorator_list))
    ]


def _names(tree: ast.Module) -> list[str]:
    return [n.name for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)]


def names_lost(old: str, new: str) -> list[str]:
    """The functions and classes of old that new does not have; nothing if Python cannot read one of them."""
    try:
        kept = set(_names(_parse(new.replace("\r\n", "\n"))))
        return _first([name for name in _names(_parse(old.replace("\r\n", "\n"))) if name not in kept])
    except ValueError:
        return []


def list_tests(source: str) -> list[str]:
    """'test_boot (10-31)' for each test; nothing for a file that Python cannot read."""
    try:
        return _first([f"{name} ({first}-{last})" for name, first, last in _tests(_parse(source))])
    except ValueError:
        return []


def _first(names: list[str]) -> list[str]:
    return names[:MAX_LISTED] + ([f"... and {len(names) - MAX_LISTED} more"] if len(names) > MAX_LISTED else [])


def change_test(source: str, name: str, code: str) -> tuple[str, int, str, str]:
    """(what it does, where, the old text there, the new text) to put code in the place of the test
    called name, after the last test if there is none with that name, or to delete it if code is empty."""
    try:
        tree = _parse(source)
    except ValueError as exc:
        raise ValueError(f"Cannot find the tests in the file ({exc}). Use edit_file.") from exc
    tests, lines = _tests(tree), source.split("\n")
    here = [(first, last) for test, first, last in tests if test == name]
    if len(here) > 1:
        raise ValueError(f"{len(here)} tests are called {name}, at the lines {' and '.join(f'{a}-{b}' for a, b in here)}: "
                         "first delete or rename all but one with edit_file.")
    have = f"The tests in the file: {', '.join(_first([t[0] for t in tests])) or 'none'}."
    if not here and name in _names(tree):
        raise ValueError(f"{name} is in the file but is not a cocotb test: change it with edit_file. {have}")

    def at(line: int) -> int:  # the offset where a line starts
        return sum(len(text) + 1 for text in lines[:line - 1])

    if not code.strip():
        if not here:
            raise ValueError(f"There is no test {name}. {have} If the user means one of them, call write_test again with its name.")
        first, last = here[0]
        after = next((i for i in range(last + 1, len(lines) + 1) if lines[i - 1].strip()), 0)
        if not after:  # the last thing in the file: the empty lines before it go too
            while first > 1 and not lines[first - 2].strip():
                first -= 1
        start = at(first)
        return "deleted", start, source[start:at(after) if after else len(source)], ""

    code = code.strip("\n")
    try:
        new = _parse(code)
    except ValueError as exc:
        raise ValueError(f"code cannot be read as Python ({exc}). Nothing was changed.") from exc
    if len(new.body) != 1 or [test[0] for test in _tests(new)] != [name]:
        raise ValueError(f"code must be one whole test and nothing else: @cocotb.test(), then async def {name}(dut): and its "
                         "body. Put an import, a constant or a helper into the file with edit_file. Nothing was changed.")
    if here:
        first, last = here[0]
        start = at(first)
        return "replaced", start, source[start:at(last + 1) - 1], code
    last = tests[-1][2] if tests else len(source.rstrip("\n").split("\n"))
    start = min(at(last + 1) - 1, len(source))  # the end of that line
    return "added", start, "", f"\n\n\n{code}" if source.strip() else code
