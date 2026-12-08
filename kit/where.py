#!/usr/bin/env python3
"""Where a program with no sanitizer died: run a command and, if a process it started is killed by a fault signal,
say at which instruction.

  where.py OUT ROOT -- COMMAND ...

COMMAND is run as given and this exits as it did (128 + the signal's number if a signal ended it). When a process of
its family is ended by SIGSEGV, SIGBUS, SIGILL, SIGFPE or SIGABRT, this JSON object is written to OUT (and {} when
none was, so that a run in which nothing died can be told from one this could not follow):

  {"signal": "SIGSEGV",
   "pc": ["tool", 4409],                 the file the instruction is in and its offset in that file, or null when the
                                         instruction pointer was in no file at all (a jump to an address of the input's)
   "from": ["tool", 4630],               when pc is not in a file under ROOT: the first word on the stack that points
                                         into code of a file under ROOT (read off the stack, not unwound: a hint)
   "address": 0}                         the address the fault was on, as the kernel reported it

A file's place is its path under ROOT when it is there, else its name alone, so the same fault reads the same wherever
the tree was built; the offset is the instruction's place in the file, which address randomization does not move.

It follows the family with ptrace (Linux, x86-64 and arm64), so it needs no debugger and no core file. A signal the
program handles itself and lives through (a sanitizer's, a runtime's) is not reported: only the one a process died of.
Nothing here decides what counts: the kit's checks read OUT and do that.
"""
import ctypes
import json
import os
import platform
import signal
import sys

FAULTS = {signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGABRT}
TRACEME, PEEK, CONT, GETREGS, SETOPTIONS, GETSIGINFO, GETREGSET = 0, 2, 7, 12, 0x4200, 0x4202, 0x4204
FOLLOW = 0x2 | 0x4 | 0x8 | 0x10 | 0x100000  # forks, vforks, clones and execs; and if this dies, so do they
WALL = 0x40000000


class Vec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("len", ctypes.c_size_t)]


def tracer():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.ptrace.restype, libc.ptrace.argtypes = ctypes.c_long, [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
    return libc.ptrace


def registers(ptrace, pid):
    """(instruction pointer, stack pointer) of a stopped process, or (None, None) on a machine this does not know."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        regs = (ctypes.c_ulonglong * 27)()
        if ptrace(GETREGS, pid, None, ctypes.byref(regs)) == 0:
            return regs[16], regs[19]
    elif machine in ("aarch64", "arm64"):
        regs = (ctypes.c_ulonglong * 34)()
        vec = Vec(ctypes.addressof(regs), ctypes.sizeof(regs))
        if ptrace(GETREGSET, pid, 1, ctypes.byref(vec)) == 0:
            return regs[32], regs[31]
    return None, None


def mappings(pid):
    """[(start, end, executable, offset in the file, the file)] for every part of a file the process has mapped."""
    out = []
    try:
        with open(f"/proc/{pid}/maps") as f:
            for row in f:
                parts = row.split(None, 5)
                if len(parts) == 6 and parts[5].startswith("/"):
                    start, _, end = parts[0].partition("-")
                    out.append((int(start, 16), int(end, 16), "x" in parts[1], int(parts[2], 16), parts[5].rstrip("\n")))
    except (OSError, ValueError):
        pass
    return out


def place(maps, address, root, code=False):
    """(the file as it is named, the offset in it, whether it is under root) for an address, or None when no file is there."""
    for start, end, runs, offset, path in maps:
        if start <= address < end and (runs or not code):
            path = path[:-len(" (deleted)")] if path.endswith(" (deleted)") else path
            inside = bool(root) and (path == root or path.startswith(root.rstrip("/") + "/"))
            return (path[len(root.rstrip("/")) + 1:] if inside and path != root else os.path.basename(path)), address - start + offset, inside
    return None


def seen(ptrace, pid, sig, root):
    """What a process stopped at a fault signal shows of where it is."""
    pc, sp = registers(ptrace, pid)
    info, maps = (ctypes.c_ulonglong * 16)(), mappings(pid)
    address = info[2] if ptrace(GETSIGINFO, pid, None, ctypes.byref(info)) == 0 and sig != signal.SIGABRT else None
    at = place(maps, pc, root) if pc is not None else None
    out = {"signal": signal.Signals(sig).name, "pc": list(at[:2]) if at else None, "address": address}
    if (not at or not at[2]) and sp is not None:  # died in a library, or nowhere: the first of the tree's own code on the stack
        try:
            with open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
                mem.seek(sp)
                stack = mem.read(8 * 512)
        except (OSError, ValueError, OverflowError):
            stack = b""
        for i in range(0, len(stack) - 7, 8):
            back = place(maps, int.from_bytes(stack[i:i + 8], sys.byteorder), root, code=True)
            if back and back[2]:
                out["from"] = list(back[:2])
                break
    return out


def main(argv):
    if len(argv) < 4 or argv[2] != "--":
        sys.exit(__doc__.split("\n\n")[1])
    out, root, command = argv[0], os.path.realpath(argv[1]) if argv[1] else "", argv[3:]
    ptrace = tracer()
    child = os.fork()
    if child == 0:
        ptrace(TRACEME, 0, None, None)
        os.kill(os.getpid(), signal.SIGSTOP)  # wait for the tracer to say what to follow
        try:
            os.execvp(command[0], command)
        except OSError:
            os._exit(127)
    os.waitpid(child, 0)
    ptrace(SETOPTIONS, child, None, FOLLOW)
    ptrace(CONT, child, None, None)
    known, at, code, found = {child}, {}, 0, None
    while True:
        try:
            pid, status = os.waitpid(-1, WALL)
        except ChildProcessError:
            break
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            if os.WIFSIGNALED(status) and found is None and at.get(pid, {}).get("signal") == signal.Signals(os.WTERMSIG(status)).name:
                found = at[pid]  # the first of the family to die of the fault it was seen at
            if pid == child:
                code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
            continue
        if not os.WIFSTOPPED(status):
            continue
        sig, event = os.WSTOPSIG(status), status >> 16
        if event or sig == signal.SIGTRAP:  # a fork, an exec: ptrace's own stops
            deliver = 0
        elif sig == signal.SIGSTOP and pid not in known:  # a new process of the family, stopped as it is born
            deliver = 0
        else:
            deliver = sig
            if sig in FAULTS:
                at[pid] = seen(ptrace, pid, sig, root)  # the latest: a handler may have lived through an earlier one
        known.add(pid)
        ptrace(CONT, pid, None, ctypes.c_void_p(deliver))
    try:  # always written, so that "no process died of a fault" can be told from "this could not run"
        with open(out, "w", encoding="utf-8") as f:
            f.write(json.dumps(found or {}) + "\n")
    except OSError:
        pass
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
