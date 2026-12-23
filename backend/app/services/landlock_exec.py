"""Run a command that can reach only the files it is given (Linux Landlock).

    python -I landlock_exec.py [--ro PATH]... [--rw PATH]... -- CMD [ARG]...

Landlock lets an unprivileged process give up filesystem access for itself and every
process it starts. This wrapper allows reading (and running) files under each --ro path;
under each --rw path, reading, writing, and creating or removing directories and regular
files, but not running files nor making links, FIFOs, sockets or devices (a link made
there could lead an unconfined reader elsewhere); and nothing else: no other file
anywhere can be read, written, created or deleted, /proc included (so a tool cannot read
the server's environment through /proc/<pid>/environ). Then it execs CMD.

It needs no privileges and no mount, which the container's seccomp profile refuses. A
kernel without Landlock makes it exit with LANDLOCK_UNAVAILABLE before CMD runs: it never
runs CMD unconfined. Standard library only: it runs as a script, before the app's imports.
"""

import ctypes
import os
import stat
import sys

LANDLOCK_UNAVAILABLE = 97

_SYS = {"x86_64": (444, 445, 446), "aarch64": (444, 445, 446)}
_PR_SET_NO_NEW_PRIVS = 38
_RULE_PATH_BENEATH = 1
_CREATE_RULESET_VERSION = 1

# Filesystem rights by Landlock ABI version.
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
REMOVE_DIR, REMOVE_FILE, MAKE_CHAR, MAKE_DIR = 1 << 4, 1 << 5, 1 << 6, 1 << 7
MAKE_REG, MAKE_SOCK, MAKE_FIFO, MAKE_BLOCK, MAKE_SYM = 1 << 8, 1 << 9, 1 << 10, 1 << 11, 1 << 12
REFER, TRUNCATE, IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_ABI1 = (1 << 13) - 1


def _handled(abi: int) -> int:
    rights = _ABI1
    if abi >= 2:
        rights |= REFER
    if abi >= 3:
        rights |= TRUNCATE
    if abi >= 5:
        rights |= IOCTL_DEV
    return rights


# A rule on a file (not a directory) may only carry the rights that apply to files.
_FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
_READ = EXECUTE | READ_FILE | READ_DIR
# No EXECUTE, MAKE_SYM, MAKE_FIFO, MAKE_SOCK, MAKE_CHAR, MAKE_BLOCK, IOCTL_DEV, and no
# REFER (so nothing is linked or renamed in from another directory).
_WRITE = READ_FILE | READ_DIR | WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_DIR | MAKE_REG | TRUNCATE


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _fail(msg: str, code: int = LANDLOCK_UNAVAILABLE) -> None:
    sys.stderr.write(f"landlock_exec: {msg}\n")
    sys.exit(code)


def restrict(ro: list[str], rw: list[str]) -> int:
    """Confine this process to ro (read) and rw (read and write). Returns the ABI version."""
    nums = _SYS.get(os.uname().machine)
    if nums is None:
        _fail(f"unsupported machine {os.uname().machine}")
    create, add, restrict_self = nums
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    libc.prctl.restype = ctypes.c_int
    # syscall and prctl are variadic: pass every argument with its C width.
    abi = libc.syscall(ctypes.c_long(create), ctypes.c_void_p(None), ctypes.c_size_t(0),
                       ctypes.c_uint32(_CREATE_RULESET_VERSION))
    if abi < 1:
        _fail(f"Landlock is not available on this kernel (errno {ctypes.get_errno()})")
    handled = _handled(abi)
    attr = _RulesetAttr(handled)
    ruleset = libc.syscall(ctypes.c_long(create), ctypes.byref(attr),
                           ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0))
    if ruleset < 0:
        _fail(f"landlock_create_ruleset failed (errno {ctypes.get_errno()})")
    try:
        for paths, rights in ((ro, _READ), (rw, _WRITE)):
            for path in paths:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    allowed = rights & handled
                    if not stat.S_ISDIR(os.fstat(fd).st_mode):
                        allowed &= _FILE_RIGHTS
                    rule = _PathBeneath(allowed, fd)
                    if libc.syscall(ctypes.c_long(add), ctypes.c_int(ruleset), ctypes.c_int(_RULE_PATH_BENEATH),
                                    ctypes.byref(rule), ctypes.c_uint32(0)) != 0:
                        _fail(f"landlock_add_rule failed for {path} (errno {ctypes.get_errno()})", 1)
                finally:
                    os.close(fd)
        if libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1), ctypes.c_ulong(0),
                      ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
            _fail(f"prctl(NO_NEW_PRIVS) failed (errno {ctypes.get_errno()})", 1)
        if libc.syscall(ctypes.c_long(restrict_self), ctypes.c_int(ruleset), ctypes.c_uint32(0)) != 0:
            _fail(f"landlock_restrict_self failed (errno {ctypes.get_errno()})", 1)
    finally:
        os.close(ruleset)
    return abi


def main(argv: list[str]) -> None:
    ro: list[str] = []
    rw: list[str] = []
    i = 0
    while i < len(argv) and argv[i] != "--":
        if argv[i] in ("--ro", "--rw") and i + 1 < len(argv):
            (ro if argv[i] == "--ro" else rw).append(argv[i + 1])
            i += 2
        else:
            _fail(f"bad argument {argv[i]!r}", 2)
    cmd = argv[i + 1:]
    if not cmd:
        _fail("no command given", 2)
    try:
        restrict(ro, rw)
    except OSError as exc:
        _fail(f"cannot open a path to allow: {exc}", 1)
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main(sys.argv[1:])
