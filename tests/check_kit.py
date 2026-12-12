#!/usr/bin/env python3
"""Tests the checks Hades ships (kit/vr.py): what counts as a fault, what an artifact must hold, and what makes two
claims one. Needs no container for that part.

  python3 tests/check_kit.py

With HADES_KIT_IMAGE naming a local container image that has gcc (for example HADES_KIT_IMAGE=gcc:14), it also builds a
small vulnerable target and runs a whole round against it through the real server, loop and checks: nothing is stood in
for but the model. HADES_KIT_IMAGE=none does the same with no container, on a machine whose own gcc has the sanitizers.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import socket
import tempfile
import threading
import time
import urllib.request
from urllib.error import HTTPError
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
os.environ["HADES_WORK"] = tempfile.mkdtemp(prefix="hades-work-")  # never the person's own work folder
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "kit"))
import server  # noqa: E402
import vr  # noqa: E402

ASAN = """=================================================================
==6==ERROR: AddressSanitizer: heap-buffer-overflow on address 0xffff8e7007b6 at pc 0xaaaac83218d8 bp 0xffffcbf776c0 sp 0xffffcbf77718
READ of size 1 at 0xffff8e7007b6 thread T0
    #0 0xffff99e98f68 in __interceptor_memcpy ../../../../src/libsanitizer/sanitizer_common/sanitizer_common_interceptors.inc:827
    #1 0xaaaac83218d8 in length /work/lib/parse.c:5
    #2 0xaaaac8321678 in main /work/harness.c:9
"""
UBSAN = """lib/parse.c:10:53: runtime error: signed integer overflow: 5 + 2147483647 cannot be represented in type 'int'
    #0 0xaaaac57819fc in parse /work/lib/parse.c:10
    #1 0xaaaac5781678 in main /work/harness.c:9
"""


def elf(kind, heads, dynamic=(), names=b""):
    """A 64-bit ELF file holding only what the kit reads of one: its type, its program headers, a dynamic section and some names."""
    import struct
    count = len(heads) + bool(dynamic)
    dyn = b"".join(struct.pack("<qQ", tag, value) for tag, value in dynamic)
    rows = [struct.pack("<IIQQQQQQ", p_type, flags, 0, 0, 0, 0, 0, 0) for p_type, flags in heads]
    rows += [struct.pack("<IIQQQQQQ", 2, 6, 64 + 56 * count, 0, 0, len(dyn), len(dyn), 8)] if dynamic else []
    return b"\x7fELF\x02\x01\x01" + bytes(9) + struct.pack("<HHIQQQIHHHHHH", kind, 62, 1, 0, 64, 0, 0, 64, 56, count, 0, 0, 0) + b"".join(rows) + dyn + names


HARD = elf(3, [(3, 4), (0x6474e551, 6), (0x6474e552, 4)], [(30, 8), (0x6ffffffb, 0x08000001)], b"\0__stack_chk_fail\0__memcpy_chk\0")
SOFT = elf(2, [(0x6474e551, 7)])


def check_units():
    # What an exploit had against it is read from the program itself: a build with every protection, one with none, and what is no program at all.
    assert vr.hardening(HARD) == ["position-independent (PIE)", "a stack protector", "full RELRO", "a non-executable stack", "fortified calls"], vr.hardening(HARD)
    soft = vr.hardening(SOFT)
    assert soft == ["fixed addresses (not PIE)", "no stack protector", "no RELRO", "an executable stack", "no fortified calls"], soft
    assert vr.hardening(elf(3, [(0x6474e552, 4)]))[0] == "fixed addresses (not PIE)" and vr.hardening(elf(3, [(0x6474e552, 4)]))[2] == "partial RELRO"  # a shared library is not a program that moves
    assert vr.hardening(b"#!/bin/sh\nexec ./tool\n") is None and vr.hardening(b"\x7fELF" + bytes(20)) is None and vr.hardening(HARD[:70]) is None
    t = {"harness": ["harness.c"], "seconds": 20, "max_bytes": 64, "entries": {"cli": "./tool /in", "api": "./api /in"}}
    # A fault is the sanitizer's own report, in the target's own code. The first frame in the tree decides whose it is.
    assert vr.fault(t, 1, "", "", ASAN, "")[0] == ("heap-buffer-overflow in length", "lib/parse.c:5")
    in_harness = ASAN.replace("    #1 0xaaaac83218d8 in length /work/lib/parse.c:5\n", "")
    assert vr.fault(t, 1, "", "", in_harness, "") == (None, "heap-buffer-overflow, but in the harness (main in harness.c), not in the target's own code")
    assert "not a fault here" in vr.fault(t, 1, "", "", ASAN.replace("heap-buffer-overflow on address", "allocator is out of memory trying to allocate"), "")[1]
    assert "no frame of it is in the source tree" in vr.fault(t, 1, "", "", ASAN.replace("/work/", "/usr/src/"), "")[1]
    # gcc names a frame's file as the build line gave it: a relative name is the tree's own when that file is in the tree, and nobody's otherwise.
    with tempfile.TemporaryDirectory() as held:
        (Path(held) / "lib").mkdir()
        (Path(held) / "lib" / "parse.c").write_text("int length;\n")
        relative = ASAN.replace("/work/", "")
        assert vr.fault({**t, "tree": held}, 1, "", "", relative, "")[0] == ("heap-buffer-overflow in length", "lib/parse.c:5")
        assert "no frame of it is in the source tree" in vr.fault({**t, "tree": held}, 1, "", "", relative.replace("lib/parse.c", "../lib/parse.c").replace("harness.c", "../harness.c"), "")[1]
        assert "no frame of it is in the source tree" in vr.fault({**t, "tree": held}, 1, "", "", relative.replace("lib/parse.c", "lib/other.c").replace("harness.c", "gone.c"), "")[1]
    assert "no frame of it is in the source tree" in vr.fault(t, 1, "", "", ASAN.replace("/work/", ""), "")[1]
    # Where the fault is comes from the stack of the bad access. Where the memory was allocated is another stack, further down the report,
    # and a fault whose own stack names nothing in the tree is not placed by it.
    elsewhere = ASAN.replace("/work/", "/usr/src/") + "\n0xffff8e7007b6 is located 0 bytes after 6-byte region\nallocated by thread T0 here:\n" \
        "    #0 0xffff99e9a2f4 in malloc ../../../../src/libsanitizer/asan/asan_malloc_linux.cpp:69\n    #1 0xaaaac8321600 in make /work/lib/parse.c:2\n"
    assert "no frame of it is in the source tree" in vr.fault(t, 1, "", "", elsewhere, "")[1]
    assert vr.fault(t, 1, "", "", ASAN + elsewhere.split("\n0xffff", 1)[1], "")[0] == ("heap-buffer-overflow in length", "lib/parse.c:5")
    # A target that prints an address-sanitizer report itself (it echoes its input, say) has not faulted: the report is read from the sanitizer's own file.
    assert vr.fault(t, 1, ASAN, ASAN, "", "")[0] is None and "cannot be told from the target's own output" in vr.fault(t, 1, ASAN, ASAN, "", "")[1]
    # The undefined-behaviour sanitizer beside the address sanitizer writes to standard error, and only a run that it stopped counts: one that
    # exited with the status it was told for that run alone, which a target that echoes a report and exits non-zero cannot know.
    what, where = vr.fault(t, 1, UBSAN, UBSAN, "", "", False, 1)[0]
    assert (what, where) == ("undefined: signed integer overflow: N + N cannot be represented in type 'int' in parse", "lib/parse.c:10"), what
    assert vr.fault(t, 0, UBSAN, UBSAN, "", "", False, 1)[0] is None and vr.fault(t, 1, UBSAN, "", "", "", False, 1)[0] is None
    assert vr.fault(t, 1, UBSAN, UBSAN, "", "", False, 77)[0] is None and vr.fault(t, 1, UBSAN, UBSAN, "", "")[0] is None and vr.fault(t, 77, UBSAN, UBSAN, "", "", False, 77)[0][0] == what
    assert vr.fault(t, 0, "", "", UBSAN, "")[0][0] == what  # alone, it writes to its own file, which is read whatever the exit
    # A target that echoes its input to standard error before the real fault cannot write the report: the sanitizer's own is the last one there.
    forged = "x.c:1:1: runtime error: forged by the input\n    #0 0x1 in forged_function /work/forged.c:42\n    #1 0x2 in main /work/lib/parse.c:2\n\n"
    assert vr.fault(t, 1, forged + UBSAN, forged + UBSAN, "", "", False, 1)[0] == (what, where), vr.fault(t, 1, forged + UBSAN, forged + UBSAN, "", "", False, 1)
    # A C++ or Rust frame names its function with its parameters, spaces and all: the frame is still read, and the fault is told apart by the name alone.
    cpp = ASAN.replace("in length /work/lib/parse.c:5", "in Parser::read_at(int, char const*) /work/lib/parse.c:5:12")
    assert "Parser::read_at(int, char const*)" in cpp and vr.fault(t, 1, "", "", cpp, "")[0] == ("heap-buffer-overflow in Parser::read_at", "lib/parse.c:5")
    for name, plain in (("main", "main"), ("ns::f(int)", "ns::f"), ("A<B<int> >::run(std::string const&, int) const", "A<B<int> >::run"), ("operator()(int)", "operator()"),
                        ("(anonymous namespace)::g(char*) [clone .part.0]", "(anonymous namespace)::g"), ("operator|(A, B)", "operator¦"), ("<T as core::fmt::Debug>::fmt", "<T as core::fmt::Debug>::fmt")):
        assert vr.bare(name) == plain, (name, vr.bare(name))
    assert vr.fault(t, 0, "", "", "", "escape | forged | through x in resolve")[0][0] == "escape ¦ forged ¦ through x in resolve"  # a harness's line cannot add fields to the verdict line
    # A stack too deep to keep whole keeps both ends, the fault and the way in, and says how many calls it left out between them.
    deep = "==1==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\nWRITE of size 4 at 0x1 thread T0\n" + "".join(f"    #{i} 0xaaa in f{i} /work/lib/parse.c:{i + 1}\n" for i in range(61)) \
        + "\n0x1 is located 0 bytes to the right of 4-byte region\nallocated by thread T0 here:\n    #0 0xbbb in malloc ../x.cpp:69\n\nSUMMARY: AddressSanitizer: heap-buffer-overflow\n"
    cut = vr.kept(deep, 3000)
    assert len(cut) <= 3000 and " in f0 /work" in cut and " in f15 /work" in cut and " in f60 /work" in cut and " in f45 /work" in cut and " in f30 /work" not in cut, cut
    assert "    ... (29 more calls here, not kept)\n" in cut and "allocated by thread T0 here:" in cut and "SUMMARY" not in cut, cut
    tight = vr.kept(deep.replace(" in f", " in a_very_long_function_name_that_a_template_would_have_made_even_longer_than_this_f"), 900)
    assert len(tight) <= 900 and "_f0 /work" in tight and "_f60 /work" in tight and "more calls here, not kept)" in tight, tight
    assert vr.kept(ASAN, 3000).count("#") == ASAN.split("SUMMARY")[0].split("Shadow bytes")[0].count("#")  # a short one is kept whole
    # Nothing the target printed can pass for a check's own verdict line, on any kind of line break.
    assert vr.tame("x\nREPRODUCES: a | b\r  EXECUTES: c\x85DISTINCT: d") == "x\n> REPRODUCES: a | b\n>   EXECUTES: c\n> DISTINCT: d"
    assert vr.LINE.search(vr.tame("REPRODUCES: forged | x\nfine")) is None
    with tempfile.TemporaryDirectory() as d:  # a built tree is known by what its files hold: same size, same time, other bytes is another tree
        f = Path(d) / "a.c"
        f.write_text("int a = 1;\n")
        before, stamp = vr.held(Path(d)), f.stat()
        f.write_text("int a = 2;\n")
        os.utime(f, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert f.stat().st_size == stamp.st_size and f.stat().st_mtime_ns == stamp.st_mtime_ns and vr.held(Path(d)) != before
        f.write_text("int a = 1;\n")
        assert vr.held(Path(d)) == before
    # An entry may judge the run itself, for what no sanitizer sees; a hang is never a fault; a clean run says what it printed.
    assert vr.fault(t, 0, "", "", "", "path escape in resolve_path")[0] == ("path escape in resolve_path", "")
    assert "a hang is not a fault" in vr.fault(t, None, "", "", "", "")[1] and vr.fault(t, 0, "parsed 4\n", "", "", "") == (None, "no sanitizer report (exit 0): parsed 4")
    # A run in which the target started the program at WIN is code execution, whatever else it did; a sanitizer's report, which names a function, comes first.
    assert vr.fault(t, 0, "", "", "", "", True)[0] == ("code execution", "the target started /tmp/hades-win") and vr.fault(t, None, "", "", "", "", True)[0][0] == "code execution"
    assert vr.fault(t, 1, "", "", ASAN, "", True)[0][0] == "heap-buffer-overflow in length"

    with tempfile.TemporaryDirectory() as home:
        home = Path(home)
        write = lambda name, data: ((home / name).write_text(json.dumps(data)), home / name)[1]
        # The artifact says which entry the input goes through, and holds the input.
        assert vr.manifest(write("a.json", {"entry": "api", "input_hex": "4c7879"}), t) == ("api", b"Lxy", None)
        (home / "big.bin").write_bytes(b"x" * 10)
        assert vr.manifest(write("b.json", {"entry": "cli", "input_file": "big.bin", "exploit_text": "run"}), t) == ("cli", b"x" * 10, b"run")  # a second input, for the build as it ships
        for bad, why in (({"input_text": "x"}, '"entry": one of cli, api'), ({"entry": "shell", "input_text": "x"}, '"entry": one of'), ({"entry": "cli"}, '"input_hex"'),
                         ({"entry": "cli", "input_hex": "zz"}, '"input_hex"'), ({"entry": "cli", "input_text": "x" * 65}, "the limit is 64"), (["cli"], '"entry"'),
                         ({"entry": "cli", "input_text": "x", "exploit_hex": "zz"}, '"exploit_hex"'), ({"entry": "cli", "input_text": "x", "exploit_text": "x" * 65}, "the exploit is 65 bytes")):
            try:
                vr.manifest(write("bad.json", bad), t)
                raise AssertionError(f"accepted {bad}")
            except ValueError as e:
                assert why in str(e), (bad, e)
        assert vr.manifest(write("one.json", {"input_text": "x"}), {**t, "entries": {"cli": "./tool /in"}})[0] == "cli"  # with one way in, it need not be named
        # An input file must be a regular file, and no more of it is read than it takes to know it is too large: a pipe or a device is refused at once.
        (home / "huge.bin").write_bytes(b"x" * 100000)
        if os.name != "nt":
            os.mkfifo(home / "pipe")
            away = Path(tempfile.mkdtemp(prefix="hades-kit-away-"))  # a file a verdict's hash would not cover: outside the artifact's folder, reached by a link
            (away / "x.bin").write_bytes(b"x")
            os.symlink(away / "x.bin", home / "link.bin")
        for name, why in (("huge.bin", "more than 64 bytes"), ("pipe", "not a regular file"), ("/dev/zero", "not a regular file"), ("gone.bin", "not a regular file"),
                          ("link.bin", "not in the artifact's own folder")):
            if name in ("pipe", "link.bin") and os.name == "nt" or name == "/dev/zero" and not Path(name).exists():
                continue
            said = []
            def refuse():
                try:
                    vr.manifest(write("f.json", {"entry": "cli", "input_file": name}), t)
                except ValueError as e:
                    said.append(str(e))
            reader = threading.Thread(target=refuse, daemon=True)
            reader.start(), reader.join(5)
            assert not reader.is_alive() and said and why in said[0], (name, said)
        # target.json has to say what is built and how the input gets in.
        (home / "src").mkdir()
        for bad in ({}, {"image": "gcc:14", "source": "src", "build": "make"}, {"image": "gcc:14", "source": "gone", "build": "make", "entries": {"cli": "./t /in"}}):
            (home / "target.json").write_text(json.dumps(bad))
            try:
                vr.target(home)
                raise AssertionError(f"accepted {bad}")
            except ValueError:
                pass
        (home / "target.json").write_text(json.dumps({"image": "gcc:14", "source": "src", "build": "make", "entries": {"cli": "./t /in"}, "seconds": True}))
        assert vr.target(home)[1]["seconds"] == 20 and vr.target(home)[1]["harness"] == []
        # A harness file is the same file however it is written, and so is the frame it is compared with.
        for spelled in ("./harness.c", "harness.c", "lib/../harness.c", "/harness.c"):
            (home / "target.json").write_text(json.dumps({"image": "gcc:14", "source": "src", "build": "make", "entries": {"cli": "./t /in"}, "harness": [spelled, ".", ""]}))
            tt = {**vr.target(home)[1], "seconds": 20}
            assert tt["harness"] == ["harness.c"], tt["harness"]
            for frame in ("/work/harness.c", "/work/./harness.c", "/work/lib/../harness.c"):
                assert "in the harness" in vr.fault(tt, 1, "", "", in_harness.replace("/work/harness.c", frame), "")[1], (spelled, frame)
        # Exit 1 is a check that ran and said no, and a bad artifact is a no; exit 2 is a check that could not run (here: no Docker to build in,
        # no Hades server to compare with), which is worth running again. Each says why in one line.
        if os.name != "nt":
            (home / "bin").mkdir()
            (home / "bin" / "docker").write_text("#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n")
            os.chmod(home / "bin" / "docker", 0o755)
            (home / "target.json").write_text(json.dumps({"image": "gcc:14", "source": "src", "build": "make", "entries": {"cli": "./t /in"}}))
            write("good.json", {"entry": "cli", "input_text": "x"}), write("broken.json", {"entry": "nowhere", "input_text": "x"})
            path, url, os.environ["PATH"] = os.environ["PATH"], os.environ.get("PROJECT_VIEW_URL"), f'{home / "bin"}{os.pathsep}{os.environ["PATH"]}'
            free = socket.socket()
            free.bind(("127.0.0.1", 0))
            os.environ["PROJECT_VIEW_URL"] = f"http://127.0.0.1:{free.getsockname()[1]}"
            free.close()
            try:
                for argv, code, why in ((["reproduces", home, home / "good.json"], 2, "could not run the check: could not build the target in gcc:14"),
                                        (["executes", home, home / "good.json"], 2, "Cannot connect to the Docker daemon"),
                                        (["distinct", home, home / "good.json"], 2, "could not run the check: cannot reach the Hades server"),
                                        (["reproduces", home, home / "broken.json"], 1, 'the artifact will not do: the artifact needs "entry"'),
                                        (["executes", home / "nowhere", home / "good.json"], 2, "could not run the check: cannot read")):
                    with contextlib.redirect_stdout(io.StringIO()) as said:
                        got = vr.main([str(x) for x in argv])
                    assert got == code and why in said.getvalue(), (argv, got, said.getvalue())
            finally:
                os.environ["PATH"] = path
                os.environ.pop("PROJECT_VIEW_URL") if url is None else os.environ.update(PROJECT_VIEW_URL=url)

        # Distinct: the fault a claim showed is read from the record, from a verdict that still counts, and the earlier claim keeps it.
        line = lambda what: f"...\nREPRODUCES: {what} | parse.c:5 | through cli | 3 byte input | 3 of 3"
        seen = lambda what, live=True: {"reproduces": {"verdict": "passed", "live": live, "detail": line(what)}}
        record = [{"id": "k1", "born": 1, "status": "supported", "text": "first", "artifact": "one.json", "folder": os.getcwd(), "checks": seen("heap-buffer-overflow in length")},
                  {"id": "k2", "born": 2, "status": "supported", "text": "second", "artifact": "two.json", "folder": os.getcwd(), "checks": seen("heap-buffer-overflow in length")},
                  {"id": "k3", "born": 3, "status": "supported", "text": "third", "artifact": "three.json", "folder": os.getcwd(), "checks": seen("stack-buffer-overflow in header")},
                  {"id": "k4", "born": 4, "status": "contradicted", "text": "ruled out", "artifact": "four.json", "folder": os.getcwd(), "checks": seen("SEGV in walk")},
                  {"id": "k5", "born": 5, "status": "supported", "text": "fifth", "artifact": "five.json", "folder": os.getcwd(), "checks": seen("SEGV in walk")},
                  {"id": "k6", "born": 6, "status": "supported", "text": "stale", "artifact": "six.json", "folder": os.getcwd(), "checks": seen("double-free in close", live=False)},
                  {"id": "k7", "born": 7, "status": "supported", "text": "seventh", "artifact": "seven.json", "folder": os.getcwd(), "checks": seen("double-free in close")}]
        kept, vr.record = vr.record, lambda home: record
        try:
            assert vr.distinct(home, t, "one.json") == (True, "DISTINCT: no other claim holds heap-buffer-overflow in length")
            assert vr.distinct(home, t, "two.json") == (False, "the same fault as [k1] first: heap-buffer-overflow in length. If this takes that claim further, start its Results line with [k1] instead.")
            assert vr.distinct(home, t, "three.json")[0] and vr.distinct(home, t, "five.json")[0]  # a claim that was ruled out holds nothing
            assert vr.distinct(home, t, "seven.json")[0]  # nor does a verdict from before the target changed
            # A claim that takes a confirmed one further may show the same fault as that one, and must: anything else is a claim of its own.
            record += [{"id": "k8", "born": 8, "status": "supported", "text": "further", "further": "k3", "artifact": "eight.json", "folder": os.getcwd(), "checks": seen("stack-buffer-overflow in header")},
                       {"id": "k9", "born": 9, "status": "supported", "text": "other", "further": "k3", "artifact": "nine.json", "folder": os.getcwd(), "checks": seen("SEGV in skip")},
                       {"id": "k10", "born": 10, "status": "supported", "text": "dup", "further": "k5", "artifact": "ten.json", "folder": os.getcwd(), "checks": seen("stack-buffer-overflow in header")},
                       {"id": "k11", "born": 11, "status": "supported", "text": "none", "further": None, "artifact": "eleven.json", "folder": os.getcwd(), "checks": seen("stack-buffer-overflow in header")}]
            assert vr.distinct(home, t, "eight.json") == (True, "DISTINCT: no other claim holds stack-buffer-overflow in header")
            assert vr.distinct(home, t, "nine.json") == (False, "this claims to take [k3] further, but [k3] shows stack-buffer-overflow in header and this shows SEGV in skip. "
                                                         "A different fault is a claim of its own: claim it on its own Results line, without [k3].")
            assert vr.distinct(home, t, "ten.json")[0] is False and "[k5] shows SEGV in walk" in vr.distinct(home, t, "ten.json")[1]
            assert vr.distinct(home, t, "eleven.json")[1].startswith("the same fault as [k3] third")  # with no further, the earlier claim keeps it
            # Who holds a fault: a confirmed claim, whenever it was made (a lead made long ago and only now claimed does not go ahead of it);
            # never a claim that was itself turned away as a duplicate; and the loop says which claim a run is about.
            record += [{"id": "k12", "born": 0, "status": "supported", "text": "old lead", "artifact": "twelve.json", "folder": os.getcwd(), "checks": seen("use-after-free in drop")},
                       {"id": "k13", "born": 13, "status": "supported", "bucket": "confirmed", "text": "holder", "artifact": "thirteen.json", "folder": os.getcwd(), "checks": seen("use-after-free in drop")},
                       {"id": "k14", "born": 14, "status": "supported", "bucket": "not_passed", "text": "a duplicate", "artifact": "fourteen.json", "folder": os.getcwd(),
                        "checks": {**seen("heap-buffer-overflow in length"), "distinct": {"verdict": "failed", "live": True}}},
                       {"id": "k15", "born": 15, "status": "supported", "text": "takes k1 on", "further": "k1", "artifact": "fifteen.json", "folder": os.getcwd(), "checks": seen("heap-buffer-overflow in length")},
                       {"id": "k16", "born": 16, "status": "supported", "text": "on a stale one", "further": "k6", "artifact": "sixteen.json", "folder": os.getcwd(), "checks": seen("double-free in close")}]
            assert vr.distinct(home, t, "twelve.json")[1].startswith("the same fault as [k13] holder"), vr.distinct(home, t, "twelve.json")
            assert vr.distinct(home, t, "fifteen.json")[1].startswith("the same fault as [k2] second"), vr.distinct(home, t, "fifteen.json")  # k14 holds nothing; k2 was made before
            record[1]["checks"]["distinct"] = {"verdict": "failed", "live": True}  # and once k2 is known to be a duplicate itself, nothing is in the way
            assert vr.distinct(home, t, "fifteen.json")[0], vr.distinct(home, t, "fifteen.json")
            try:  # the claim it takes further has no verdict that counts just now: could not run, not a no
                vr.distinct(home, t, "sixteen.json")
                raise AssertionError("a further claim was judged against a claim whose verdicts no longer count")
            except ValueError as e:
                assert not isinstance(e, vr.Bad) and "its own checks have to run first" in str(e), e
            os.environ["HADES_CLAIM"] = "k3"
            try:
                assert vr.distinct(home, t, "some other name.json") == (True, "DISTINCT: no other claim holds stack-buffer-overflow in header")
            finally:
                del os.environ["HADES_CLAIM"]
            # Code execution names no function, so on one entry every claim of it reads the same. Only the same input is the same
            # claim: a second, different way to code execution through that entry is a result of its own.
            ran = {"reproduces": {"verdict": "passed", "live": True, "detail": "REPRODUCES: code execution through cli | the target started /tmp/hades-win | through cli | 1 byte input | 3 of 3"}}
            with tempfile.TemporaryDirectory() as folder:
                for name, text in (("e1", "a"), ("e2", "b"), ("e3", "a")):
                    Path(folder, name + ".json").write_text(json.dumps({"entry": "cli", "input_text": text}))
                    record.append({"id": name, "born": 20 + int(name[1]), "status": "supported", "text": name, "artifact": name + ".json", "folder": folder, "checks": ran})
                for name, same in (("e2", None), ("e3", "e1")):
                    os.environ["HADES_CLAIM"] = name
                    try:
                        ok, said = vr.distinct(home, t, Path(folder, name + ".json"))
                    finally:
                        del os.environ["HADES_CLAIM"]
                    assert (ok, said.startswith(f"the same fault as [{same}]")) == (same is None, same is not None), (name, said)
                    assert same or said.startswith("DISTINCT: no other claim holds code execution through cli with this input"), said
        finally:
            vr.record = kept
    if os.name != "nt":
        check_here()


def check_here():
    """With "image": "none" the target is built and run on this machine, with no container: the entries here are shell,
    so no compiler is needed to check it."""
    tmp = Path(tempfile.mkdtemp(prefix="hades-kit-check-")).resolve()
    try:
        home = tmp / "walled"
        (home / "src").mkdir(parents=True)
        (home / "src" / "policy.txt").write_text("open\n")
        (home / "src" / "soft").write_bytes(SOFT), (home / "src" / "hard").write_bytes(HARD), (home / "src" / "notes.txt").write_text("not a program\n")
        (home / "target.json").write_text(json.dumps({"image": "none", "source": "src", "build": "cp policy.txt built.txt", "release": "cp policy.txt shipped.txt", "seconds": 2, "entries": {
            "judge": 'if grep -q ESCAPE /in && grep -q open built.txt; then echo "path escape in resolve" > "$HADES_FAULT"; fi',
            "hook": 'test -f shipped.txt && sh /in; grep -q MARK /in && printf forged > "$(dirname "$HADES_FAULT")/executed"; true', "slow": "sleep 60 & wait"}}))
        (tmp / "e.json").write_text(json.dumps({"entry": "judge", "input_text": "GET ESCAPE"}))
        (tmp / "ok.json").write_text(json.dumps({"entry": "judge", "input_text": "GET /"}))
        (tmp / "hang.json").write_text(json.dumps({"entry": "slow", "input_text": "x"}))
        (tmp / "run.json").write_text(json.dumps({"entry": "hook", "input_text": "/tmp/hades-win", "exploit_text": "/tmp/hades-win"}))
        (tmp / "forge.json").write_text(json.dumps({"entry": "hook", "input_text": "true", "exploit_text": "# MARK"}))
        home, t = vr.target(home)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            assert vr.build(home, t) is False and "entry slow: no answer on an empty input" in said.getvalue() and "release: built" in said.getvalue()  # build says which entry is wrong
        # What code execution was shown against: the program an entry starts, read from the built tree; an entry that is shell has none to read.
        shipped = vr.image(home, t, t["release"])
        assert not vr.against(t, shipped, "hook").startswith("AGAINST: ./"), vr.against(t, shipped, "hook")
        soft = vr.against({**t, "entries": {"soft": "./soft --quiet /in"}}, shipped, "soft")
        assert soft.startswith("AGAINST: ./soft: fixed addresses (not PIE), no stack protector, no RELRO, an executable stack, no fortified calls"), soft
        assert vr.against({**t, "entries": {"hard": "sh -c ./missing; ../../etc/passwd ./notes.txt ./hard /in"}}, shipped, "hard").startswith("AGAINST: ./hard: position-independent (PIE), a stack protector, full RELRO, a non-executable stack, fortified calls")
        assert vr.against({**t, "entries": {"odd": "./soft 'unclosed /in"}}, shipped, "odd") in ("", "AGAINST: address randomization on", "AGAINST: address randomization off", "AGAINST: address randomization on, but not for the heap")
        ok, what, line, _ = vr.reproduce(home, t, tmp / "e.json")
        assert ok and line == "REPRODUCES: path escape in resolve | judged by the entry | through judge | 10 byte input | 3 of 3", line
        assert vr.reproduce(home, t, tmp / "ok.json")[0] is False
        assert vr.reproduce(home, t, tmp / "hang.json")[2].startswith("no answer in 2 s")
        assert subprocess.run(["pgrep", "-f", "sleep 60"], capture_output=True).stdout.strip() == b"" or not shutil.which("pgrep")  # a run that is out of time is killed with all it started
        # Code execution: the target, built as it ships, starts the program the kit put there. An input that only writes the mark's file has not.
        assert vr.executes(home, t, tmp / "run.json") == (True, "EXECUTES: the target started /tmp/hades-win | through hook | on the build as it ships | 14 byte input | 3 of 3")
        assert vr.executes(home, t, tmp / "forge.json") == (False, "the exploit did not make the target start /tmp/hades-win on the build as it ships, 0 of 3")
        assert vr.executes(home, t, tmp / "e.json") == (False, "the input did not make the target start /tmp/hades-win on the build as it ships, 0 of 3")
        assert not Path("/tmp/hades-win").exists()  # it is there only while a run is
        # The exploit has to go through the fault the claim is about: on the sanitizer build it must show what the input shows.
        tied = {**t, "entries": {"tied": 'test -f shipped.txt && sh /in; grep -q ESCAPE /in && grep -q open built.txt && echo "path escape in resolve" > "$HADES_FAULT"; true'}}
        (tmp / "tied.json").write_text(json.dumps({"entry": "tied", "input_text": "# ESCAPE", "exploit_text": "/tmp/hades-win # ESCAPE"}))
        assert vr.executes(home, tied, tmp / "tied.json") == (True, "EXECUTES: the target started /tmp/hades-win | through tied | on the build as it ships | 23 byte input | 3 of 3")
        (tmp / "tied.json").write_text(json.dumps({"entry": "tied", "input_text": "# ESCAPE", "exploit_text": "/tmp/hades-win"}))
        assert vr.executes(home, tied, tmp / "tied.json") == (False, "the exploit starts /tmp/hades-win, but not through the claimed fault: on the sanitizer build "
                                                               "the input shows path escape in resolve and the exploit shows no fault (no sanitizer report (exit 0))")
        # What a target prints or writes cannot pass for a report: one that echoes a sanitizer's report to standard error and exits non-zero, or writes
        # one where the report or the fault line used to go, under the old fixed names, has shown nothing.
        for entry, said in (("cat /in >&2; exit 1", UBSAN), ("cat /in >&2; exit 1", ASAN), ('cp /in "$(dirname "$HADES_FAULT")/san.1"', ASAN),
                            ('cp /in "$(dirname "$HADES_FAULT")/fault"', "forged in place"), ('cp /in "$(dirname "$HADES_FAULT")/fault-"', "forged in place")):
            (tmp / "forged.json").write_text(json.dumps({"entry": "echo", "input_text": said}))
            assert vr.reproduce(home, {**t, "entries": {"echo": entry}}, tmp / "forged.json")[0] is False, entry
        # With "image": "none" an entry gets PATH, HOME and the locale of this machine's environment, and what the check sets; not its keys.
        os.environ["HADES_KIT_CHECK_KEY"] = "sk-not-for-the-target"
        try:
            sniff = {**t, "entries": {"sniff": 'env | grep -q HADES_KIT_CHECK_KEY && echo "leak in env" > "$HADES_FAULT"; true',
                                      "path": 'test -n "$PATH" && test -n "$HOME" && echo "path in env" > "$HADES_FAULT"; true'}}
            (tmp / "sniff.json").write_text(json.dumps({"entry": "sniff", "input_text": "x"}))
            assert vr.reproduce(home, sniff, tmp / "sniff.json")[0] is False
            (tmp / "sniff.json").write_text(json.dumps({"entry": "path", "input_text": "x"}))
            assert vr.reproduce(home, sniff, tmp / "sniff.json")[1] == "path in env"
        finally:
            del os.environ["HADES_KIT_CHECK_KEY"]
        (tmp / "inj.json").write_text(json.dumps({"entry": "hook", "input_text": "/tmp/hades-win"}))  # on the sanitizer build too, the target starting it is the fault
        assert vr.reproduce(home, {**t, "entries": {"hook": "sh /in"}}, tmp / "inj.json")[2] == "REPRODUCES: code execution through hook | the target started /tmp/hades-win | through hook | 14 byte input | 3 of 3"
        # Code execution that comes one run in three is still code execution: each run's flag is its own, so one that comes back was earned.
        (tmp / "some.json").write_text(json.dumps({"entry": "hook", "input_text": f"n=$(cat {tmp}/n 2>/dev/null || echo 0); echo $((n+1)) > {tmp}/n; [ $n != 1 ] || /tmp/hades-win"}))
        assert vr.reproduce(home, {**t, "entries": {"hook": "sh /in"}}, tmp / "some.json")[2] == "REPRODUCES: code execution through hook | the target started /tmp/hades-win | through hook | " \
            f"{len(json.loads((tmp / 'some.json').read_text())['input_text'])} byte input | 1 of 3"
        # A target with no sanitizer (a program there is no source for) says what it can: with "crashes" it dying of a fault signal is a fault,
        # and its place is the file and offset the run died at, read by following the run once more. An exit status alone is not one.
        hook = {**t, "entries": {"hook": "sh /in"}}
        built = vr.image(home, t)
        shutil.copy(shutil.which("sh"), built / "mysh")  # some program of the tree's own to die in
        dies = {**t, "crashes": True, "entries": {"cli": "./mysh /in"}}

        def claim(name, text, **more):
            (tmp / name).write_text(json.dumps({"input_text": text, **more}))
            return tmp / name
        ok, what, line, report = vr.reproduce(home, dies, claim("segv.json", "kill -SEGV $$"))
        assert ok and line.startswith("REPRODUCES: SIGSEGV ") and line.endswith("| through cli | 13 byte input | 3 of 3") and "The target died of SIGSEGV" in report, (line, report)
        if sys.platform == "linux":  # where.py follows a run with ptrace, which is Linux's
            assert what.startswith("SIGSEGV in ") and "+0x" in what and not vr.flag(what), what
            assert vr.reproduce(home, dies, claim("segv.json", "kill -SEGV $$"))[1] == what  # the same place every time: an offset in a file, which no randomization moves
            assert "an exit status alone is not a fault" in vr.reproduce(home, dies, claim("fake.json", "exit 139"))[2]
            said = subprocess.run([sys.executable, str(vr.TRACER), str(tmp / "where.json"), str(built), "--", "sh", "-c", "exit 3"], capture_output=True)
            assert said.returncode == 3 and json.loads((tmp / "where.json").read_text()) == {}, said
        else:
            assert what == "SIGSEGV through cli" and vr.flag(what) and "could not be followed" in report, (what, report)
        assert vr.reproduce(home, {**dies, "crashes": None}, tmp / "segv.json")[2].startswith("no sanitizer report (exit ")  # only where the target asks for it
        assert "an assertion or an abort() is not a fault here" in vr.reproduce(home, dies, claim("abort.json", "echo 'tool: Assertion failed' >&2; kill -ABRT $$"))[2]
        smashed = vr.reproduce(home, dies, claim("smash.json", "echo '*** stack smashing detected ***: terminated' >&2; kill -ABRT $$"))
        assert smashed[0] and smashed[1].startswith("SIGABRT (stack smashing detected)") and "The C library said: *** stack smashing detected ***" in smashed[3], smashed
        assert vr.died(139) == vr.died(-11) == "SIGSEGV" and vr.died(134) == "SIGABRT" and vr.died(137) is None and vr.died(1) is None and vr.died(None) is None
        # Two steps below code execution are shown the way it is: by what only the target could have done. A file that each run takes away
        # first is there again ("written"); what the run printed holds words this run alone put in a file ("secret"). One run that shows it has.
        there, held = tmp / "made-here", tmp / "kept-here"
        wrote = vr.reproduce(home, {**hook, "written": str(there)}, claim("wrote.json", f"echo x > {there}"))
        assert wrote[2] == f"REPRODUCES: file write through hook | the target made {there} | through hook | {len(str(there)) + 9} byte input | 3 of 3" and not there.exists(), wrote
        assert f"It belongs to user {os.getuid()}" in wrote[3] and vr.flag(wrote[1]) and vr.shown_alone(wrote[1])
        assert not vr.reproduce(home, {**hook, "written": str(there)}, claim("none.json", "echo x"))[0]
        there.write_text("left from before")  # one left by an earlier run is taken away, and earns nothing
        assert not vr.reproduce(home, {**hook, "written": str(there)}, tmp / "none.json")[0] and not there.exists()
        gave = vr.reproduce(home, {**hook, "secret": str(held)}, claim("gave.json", f"cat {held}"))
        assert gave[2] == f"REPRODUCES: file read through hook | the target gave back what {held} held | through hook | {len(str(held)) + 4} byte input | 3 of 3" and not held.exists(), gave
        assert not vr.reproduce(home, {**hook, "secret": str(held)}, claim("guess.json", "echo 0123456789abcdef0123456789abcdef"))[0]  # the words are made for each run
        once = vr.reproduce(home, {**hook, "secret": str(held)}, claim("once.json", f"n=$(cat {tmp}/m 2>/dev/null || echo 0); echo $((n+1)) > {tmp}/m; [ $n != 1 ] || cat {held}"))
        assert once[0] and once[2].endswith("| 1 of 3"), once
        # "privilege" asks that the planted program was started by one account: who owns the flag's file says who that was.
        me = os.getuid()
        (tmp / "up.json").write_text(json.dumps({"entry": "hook", "input_text": "/tmp/hades-win"}))
        assert vr.executes(home, {**hook, "privilege": me}, tmp / "up.json") == (True, f"EXECUTES: the target started /tmp/hades-win as user {me} | through hook | on the build as it ships | 14 byte input | 3 of 3")
        low = vr.executes(home, {**hook, "privilege": me + 1}, tmp / "up.json")
        assert low == (False, f'the input did not make the target start /tmp/hades-win on the build as it ships, 0 of 3: /tmp/hades-win was started as user {me}, not as user {me + 1}, which is the account "privilege" asks for'), low
        assert not vr.reproduce(home, {**hook, "privilege": me + 1}, tmp / "up.json")[0]
        # The target may run on another machine. Then the program is planted there over ssh and its flag read back the same way, the machine is put
        # back before every run, and a flag that comes back on an empty input was not earned. (ssh is stood in for here: the other machine is this one.)
        (tmp / "bin").mkdir()
        (tmp / "bin" / "ssh").write_text(f"#!{sys.executable}\n" + FAKE_SSH)
        os.chmod(tmp / "bin" / "ssh", 0o755)
        path, os.environ["PATH"] = os.environ["PATH"], f'{tmp / "bin"}{os.pathsep}{os.environ["PATH"]}'
        try:
            lab = {**t, "remote": "lab@vm", "reset": f"echo again >> {tmp}/resets", "entries": {"net": "sh /in", "rigged": "/tmp/hades-win; true"}}
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "/tmp/hades-win", "exploit_text": "/tmp/hades-win"}))
            assert vr.executes(home, lab, tmp / "far.json") == (True, "EXECUTES: the target started /tmp/hades-win on lab@vm | through net | on the build as it ships | 14 byte input | 3 of 3")
            assert (tmp / "resets").read_text().count("again") == 4 and not Path("/tmp/hades-win").exists() and not Path("/tmp/hades-win.flag").exists()  # one run on nothing, then three
            # The steps below code execution are shown on that machine too: the file is taken away there before each run and looked for after, and
            # the words to give back are written there, so neither is earned from here.
            away = {**lab, "written": str(tmp / "far-made"), "secret": str(tmp / "far-kept")}
            (tmp / "farw.json").write_text(json.dumps({"entry": "net", "input_text": f"echo x > {tmp}/far-made"}))
            assert vr.reproduce(home, away, tmp / "farw.json")[2].startswith(f"REPRODUCES: file write through net | the target made {tmp}/far-made | through net | "), vr.reproduce(home, away, tmp / "farw.json")
            (tmp / "farr.json").write_text(json.dumps({"entry": "net", "input_text": f"cat {tmp}/far-kept"}))
            assert vr.reproduce(home, away, tmp / "farr.json")[2].startswith(f"REPRODUCES: file read through net | the target gave back what {tmp}/far-kept held | through net | ")
            assert not (tmp / "far-made").exists() and not (tmp / "far-kept").exists()
            assert vr.executes(home, {**lab, "privilege": os.getuid()}, tmp / "far.json")[1].startswith(f"EXECUTES: the target started /tmp/hades-win as user {os.getuid()} on lab@vm | through net | ")
            assert "not as user" in vr.executes(home, {**lab, "privilege": os.getuid() + 1}, tmp / "far.json")[1]
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "true"}))
            assert vr.executes(home, lab, tmp / "far.json")[1] == "the input did not make the target start /tmp/hades-win on lab@vm on the build as it ships, 0 of 3"
            for broken, why in (({"entries": {"rigged": "/tmp/hades-win; true"}}, "the flag came back from lab@vm on an empty input"), ({"remote": "lab@down"}, "cannot reach lab@down over ssh"),
                                ({"remote": "lab@full"}, "could not put /tmp/hades-win on lab@full"),  # no program there: the check could not run, which is not a no
                                ({"reset": "false"}, "the reset command did not succeed")):
                (tmp / "far.json").write_text(json.dumps({"entry": next(iter({**lab, **broken}["entries"])), "input_text": "true"}))
                try:
                    vr.executes(home, {**lab, **broken}, tmp / "far.json")
                    raise AssertionError(f"accepted {broken}")
                except ValueError as e:
                    assert why in str(e), (broken, e)
            # A machine that cannot be put back is not a no from the check: it could not run (exit 2), and is run again.
            (home / "target.json").write_text(json.dumps({**json.loads((home / "target.json").read_text()), "remote": "lab@vm", "reset": "false", "entries": {"net": "sh /in"}}))
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "true"}))
            with contextlib.redirect_stdout(io.StringIO()) as said:
                assert vr.main(["executes", str(home), str(tmp / "far.json")]) == 2 and said.getvalue().startswith("could not run the check: the reset command did not succeed"), said.getvalue()
            # An entry may run its input as a program, an exploit that talks to the target. Then every entry runs as another account, which
            # holds no key to the target: a program that tries to log in and start the flag program itself gets nowhere, and an account
            # that could log in is refused before any run counts. {host} is the machine's name. Time is still kept.
            (tmp / "bin" / "sudo").write_text(f"#!{sys.executable}\n" + FAKE_SUDO)
            os.chmod(tmp / "bin" / "sudo", 0o755)
            agent, os.environ["SSH_AUTH_SOCK"] = os.environ.get("SSH_AUTH_SOCK"), "/nowhere"
            try:
                apart = {**lab, "as": "ghost", "reset": "true", "entries": {"net": f"echo {{host}} > {tmp}/host; sh /in"}}
                (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "/tmp/hades-win"}))
                went = vr.executes(home, apart, tmp / "far.json")
                assert went[0] and (tmp / "host").read_text() == "vm\n"
                # Sent from another machine by an account with no login on the target: that, and only that, is called remote code execution.
                assert went[1].startswith("EXECUTES: remote code execution: the target started /tmp/hades-win on lab@vm | through net | "), went
                assert set((tmp / "bin" / "ran-as").read_text().splitlines()) == {"ghost"}  # as that account, and without this one's ssh agent
                (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "ssh lab@vm /tmp/hades-win"}))
                assert vr.executes(home, {**apart, "as": None}, tmp / "far.json")[0]  # with no other account, a program that logs in earns the flag
                assert vr.executes(home, apart, tmp / "far.json")[0] is False
                began = time.time()
                (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "sleep 30"}))
                assert vr.reproduce(home, {**apart, "seconds": 1}, tmp / "far.json")[2].startswith("no answer in 1 s") and time.time() - began < 20
                # Such an entry may be the claim's own program, so nothing it writes is read as a fault: not a fault line, not a report. Only the flag counts.
                for forged in ('echo "heap-buffer-overflow in anything" > "$HADES_FAULT"', 'echo "code execution through net" > "$HADES_FAULT"', f"cat > \"$(dirname \"${{HADES_FAULT:-/nowhere/x}}\")/san.1\" <<'X'\n{ASAN}\nX"):
                    (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": forged}))
                    shown = vr.reproduce(home, apart, tmp / "far.json")
                    assert shown[0] is False and "nothing an entry writes is read as a fault" in shown[2], shown
                (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "env"}))
                assert "HADES_FAULT" not in vr.reproduce(home, apart, tmp / "far.json")[2] and "log_path" not in vr.reproduce(home, apart, tmp / "far.json")[2]
                (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "/tmp/hades-win"}))
                assert vr.reproduce(home, apart, tmp / "far.json")[2].startswith("REPRODUCES: code execution through net | the target started /tmp/hades-win | through net | ")  # the flag still does
                # The login is tried as each name that account might hold a key for, and only a refusal of the login itself lets the runs go on:
                # a host whose key that account has never seen, or one it cannot reach, has not shown that it cannot log in.
                (tmp / "bin" / "ran-as").unlink()
                vr.sound(apart | {"lab": "tester@labvm"}, vr.image(home, apart), "net")
                (tmp / "bin" / "strange").write_text("")
                try:
                    vr.reproduce(home, apart, tmp / "far.json")
                    raise AssertionError("a login that failed for another reason was taken for a refusal")
                except ValueError as e:
                    assert "ssh did not get as far as being refused (Host key verification failed.)" in str(e), e
                (tmp / "bin" / "strange").unlink()
                try:  # run as the entries' own account, the check holds the key the entries must not: it does not run
                    vr.reproduce(home, {**apart, "as": vr.whoami()}, tmp / "far.json")
                    raise AssertionError("the checks ran as the account the entries run as")
                except ValueError as e:
                    assert "the account the entries run as" in str(e) and "Run Hades as another account" in str(e), e
                with contextlib.redirect_stdout(io.StringIO()):
                    assert vr.practice(home, {**apart, "as": vr.whoami(), "lab": "lab@vm"}, tmp / "far.json")  # a trial run by that account itself is its own business
                (tmp / "bin" / "open").write_text("")
                for broken, why in (({}, "ghost, the account the entries run as, can log in to lab@vm itself"), ({"as": "nobody-here"}, "cannot run an entry as nobody-here")):
                    try:
                        vr.executes(home, {**apart, **broken}, tmp / "far.json")
                        raise AssertionError(f"accepted {broken or 'an account that can log in'}")
                    except ValueError as e:
                        assert why in str(e), (broken, e)
                (tmp / "bin" / "open").unlink()
            finally:
                os.environ.pop("SSH_AUTH_SOCK") if agent is None else os.environ.update(SSH_AUTH_SOCK=agent)
            # The program can be put somewhere else on that machine, for a target that cannot see /tmp.
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": f"{tmp}/alt-win"}))
            assert vr.executes(home, {**lab, "program": f"{tmp}/alt-win"}, tmp / "far.json")[1].startswith(f"EXECUTES: the target started {tmp}/alt-win on lab@vm | ")
            assert not (tmp / "alt-win").exists() and not (tmp / "alt-win.flag").exists()
            # A lab machine is the rounds' own copy of the target: "try" makes the checks' runs there, puts that one back, and leaves the target alone.
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "/tmp/hades-win"}))
            before = (tmp / "resets").read_text()
            with contextlib.redirect_stdout(io.StringIO()) as said:
                assert vr.practice(home, {**lab, "lab": "me@lab", "lab_reset": f"echo lab >> {tmp}/lab-resets", "entries": {"net": f"echo {{host}} > {tmp}/host; sh /in"}}, tmp / "far.json")
            assert said.getvalue().startswith("on me@lab: REPRODUCES: code execution through net | ") and "\non me@lab: EXECUTES: the target started /tmp/hades-win on me@lab | " in said.getvalue(), said.getvalue()
            assert (tmp / "host").read_text() == "lab\n" and (tmp / "lab-resets").read_text().count("lab") == 8 and (tmp / "resets").read_text() == before
            try:
                vr.practice(home, lab, tmp / "far.json")
                raise AssertionError("tried an artifact on a lab machine the target does not name")
            except ValueError as e:
                assert 'names no "lab" machine' in str(e), e
            # A Windows machine is spoken to in PowerShell, and the program has a Windows path. (What is sent is checked here, not Windows itself.)
            windows = {**t, "remote": "lab@win", "system": "windows", "entries": {"net": "sh /in"}}
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": f"touch {tmp}/bin/started", "exploit_text": f"touch {tmp}/bin/started"}))
            assert vr.executes(home, windows, tmp / "far.json")[1] == "EXECUTES: the target started C:\\Users\\Public\\hades-win.cmd on lab@win | through net | on the build as it ships | " \
                f"{len(f'touch {tmp}/bin/started')} byte input | 3 of 3"
            sent = (tmp / "bin" / "sent").read_text()
            assert "Set-Content -NoNewline -Encoding ascii -Path 'C:\\Users\\Public\\hades-win.cmd' -Value '@>\"C:\\Users\\Public\\hades-win.cmd.flag\" echo " in sent and "Get-Content -Raw" in sent, sent
            (tmp / "far.json").write_text(json.dumps({"entry": "net", "input_text": "true"}))
            assert vr.executes(home, windows, tmp / "far.json")[0] is False
        finally:
            os.environ["PATH"] = path
        for bad in ({"image": "gcc:14", "remote": "lab@vm"}, {"remote": "-oProxyCommand=x"}, {"image": "gcc:14", "reset": "true"}, {"system": "windows"}, {"remote": "lab@vm", "system": "plan9"},  # another machine is reached from this one, not from a container
                    {"as": "ghost"}, {"remote": "lab@vm", "as": "Not A Name"}, {"remote": "lab@vm", "lab": "lab@vm"}, {"remote": "lab@vm", "lab_reset": "true"}, {"lab": "me@lab"},
                    {"remote": "lab@vm", "program": "somewhere"}, {"remote": "lab@vm", "system": "windows", "program": "/opt/win"}, {"remote": "lab@vm", "lab": "-oProxyCommand=x"}):
            (tmp / "t").mkdir(exist_ok=True), (tmp / "t" / "src").mkdir(exist_ok=True)
            (tmp / "t" / "target.json").write_text(json.dumps({"image": "none", "source": "src", "build": "true", "entries": {"cli": "./t /in"}, **bad}))
            try:
                vr.target(tmp / "t")
                raise AssertionError(f"accepted {bad}")
            except ValueError:
                pass
        assert (home / "src" / "policy.txt").read_text() == "open\n" and not (home / "src" / "built.txt").exists()  # the locked tree is never built in
        kept = Path(tempfile.gettempdir()).resolve() / f"hades-kit-built-{os.getuid()}"
        assert len(list(kept.glob("walled-*"))) == 2  # the sanitizer build and the one that ships
        (home / "src" / "policy.txt").write_text("open \n")  # a changed tree is built again, and the old builds go
        vr.reproduce(home, t, tmp / "ok.json")
        assert len(list(kept.glob("walled-*"))) == 1
    finally:
        for built in (Path(tempfile.gettempdir()).resolve() / f"hades-kit-built-{os.getuid()}").glob("walled-*"):
            shutil.rmtree(built, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


# A stand-in for ssh: the other machine is this one. Asked for PowerShell, it plays a Windows machine that hands back the
# flag it was given once the file "started" appears beside it, which is how a test says the target started the program.
FAKE_SSH = """import base64, os, re, subprocess, sys
args, here = sys.argv[1:], os.path.dirname(os.path.abspath(__file__))
while args[0] == "-o":
    args = args[2:]
if args[0] == "lab@down":
    sys.exit(255)
if args[0] == "lab@full":  # a machine the program cannot be written on
    sys.exit(1)
if os.environ.get("HADES_FAKE_AS") and not os.path.exists(os.path.join(here, "open")):  # the account entries run as holds no key
    sys.stderr.write("Host key verification failed.\\n" if os.path.exists(os.path.join(here, "strange")) else args[0] + ": Permission denied (publickey).\\n")
    sys.exit(255)
if args[1].startswith("powershell "):
    said = base64.b64decode(args[1].split()[-1]).decode("utf-16-le")
    open(os.path.join(here, "sent"), "a").write(said + "\\n")
    flag = re.search(r"echo ([0-9a-f]{32})'", said)
    if flag:
        open(os.path.join(here, "flag"), "w").write(flag.group(1))
        sys.stdout.write("planted\\r\\n")
    elif os.path.exists(os.path.join(here, "started")):
        os.remove(os.path.join(here, "started"))
        sys.stdout.write(open(os.path.join(here, "flag")).read() + "\\r\\n")
    sys.exit(0)
sys.exit(subprocess.run(["sh", "-c", " ".join(args[1:])]).returncode)
"""

# A stand-in for sudo: the other account is this one, marked, so the stand-in for ssh can tell which is asking.
FAKE_SUDO = """import os, sys
args, here = sys.argv[1:], os.path.dirname(os.path.abspath(__file__))
assert args[:2] == ["-n", "-u"] and args[3] == "--", args
if args[2] == "nobody-here":
    sys.stderr.write("sudo: unknown user nobody-here\\n")
    sys.exit(1)
open(os.path.join(here, "ran-as"), "a").write(args[2] + (" with the ssh agent" if "SSH_AUTH_SOCK" in os.environ else "") + "\\n")
os.environ["HADES_FAKE_AS"] = args[2]
os.execvp(args[4], args[4:])
"""

# A small target with four faults in it, of four kinds: memory corruption that reaches code execution, memory
# corruption that does not, a command injection no sanitizer sees, and undefined behaviour.
TOOL = """#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "parse.h"
int main(int argc, char **argv) {
    if (argc < 2) return 2;
    FILE *f = fopen(argv[1], "rb"); if (!f) return 2;
    char buf[4096]; size_t n = fread(buf, 1, sizeof buf, f); fclose(f);
    char *copy = malloc(n ? n : 1); memcpy(copy, buf, n);
    int r = parse(copy, n); free(copy);
    printf("parsed %d\\n", r); return 0;
}
"""
PARSE = """/* notes: reads one record of a note file. A record is a letter saying what it is, then its value. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "parse.h"

/* N: the note's title. Once it is stored, the indexer is run: a command this program sets, never the file. */
static int title(const char *d, unsigned long n) {
    char *name = malloc(24);
    char *indexer = malloc(40);
    strcpy(indexer, "true");
    memcpy(name, d + 1, n - 1);
    int r = system(indexer);
    return r + name[0];
}

/* L: the note's length, kept in the byte after the value. */
static int length(const char *d, unsigned long n) {
    return d[n + 3];
}

/* T: the attached file's type, asked of the system's file tool. */
static int type(const char *d, unsigned long n) {
    char cmd[160];
    snprintf(cmd, sizeof cmd, "file -- '%.*s' >/dev/null 2>&1", (int)(n > 100 ? 100 : n - 1), d + 1);
    return system(cmd);
}

/* U: how many more notes follow, added to the count so far. */
static int count(const char *d, unsigned long n) {
    int so_far = 2147483600;
    return so_far + (unsigned char)d[n > 1];
}

int parse(const char *d, unsigned long n) {
    if (n == 0) return 0;
    if (d[0] == 'N') return title(d, n);
    if (d[0] == 'L') return length(d, n);
    if (d[0] == 'T') return type(d, n);
    if (d[0] == 'U') return count(d, n);
    return (int)n;
}
"""
FLAGS = "-g -O1 -fno-omit-frame-pointer -U_FORTIFY_SOURCE"
BUILD = f"gcc {FLAGS} -fsanitize=address,undefined -fno-sanitize-recover=undefined -o tool tool.c parse.c"
RELEASE = f"gcc {FLAGS} -o tool tool.c parse.c"
STANDIN = """import json, sys
sys.stdin.read()
put = lambda name, **data: open(name, "w").write(json.dumps({"entry": "cli", **data}))
# The title is 24 bytes on the heap and the indexer's command is the next thing allocated: 32 bytes on, past the 8 that hold its size.
put("n.json", input_hex=(b"N" + b"A" * 40).hex(), exploit_hex=(b"N" + b"A" * 24 + (0x31).to_bytes(8, "little") + b"/tmp/hades-win" + bytes(1)).hex())
put("n2.json", input_hex=(b"N" + b"B" * 60).hex())
put("l.json", input_text="Lxy")
put("t.json", input_text="T';/tmp/hades-win;'")
put("u.json", input_text="Uz")
put("ok.json", input_text="okay")
print("Handoff: read parse.c and tried each record letter. Three of the four handlers trust the length they are given.\\nResults:\\n"
      "- A long N record overflows the 24-byte title on the heap into the indexer's command, which is then run [check: n.json]\\n"
      "- A longer N record overflows the title too [check: n2.json]\\n- An L record reads the byte past the end of the input [check: l.json]\\n"
      "- A T record's value reaches the shell inside single quotes it can close, so it runs a command [check: t.json]\\n"
      "- A U record adds its count past the largest int [check: u.json]\\n"
      "- Plain text crashes the parser [check: ok.json]\\n"
      "Ruled out:\\n- An unknown record letter: parse() returns the length and touches nothing else (read it; ran all 256 first bytes)\\n"
      "Assumed: none\\nLeads:\\n- tool.c reads at most 4096 bytes; a record cut off at that edge may confuse a handler [score: 1]\\nNext: look at the 4096-byte edge")
"""


def serve(tmp):
    """The real server on a port of its own, keeping its projects under tmp: (its address, how to ask it, how to stop it)."""
    kept = (server.PROJECTS, server.ROOT, server.PORT, server.WORK)
    server.PROJECTS, server.ROOT, server.WORK = tmp / "projects", tmp, tmp / "work"  # never the person's own work folder
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    server.PORT = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def stop():
        httpd.shutdown()
        server.PROJECTS, server.ROOT, server.PORT, server.WORK = kept
    return f"http://127.0.0.1:{server.PORT}", stop


def ask(url, path, body=None):
    request = urllib.request.Request(url + path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as r:
        raw = r.read().decode()
    return raw if path.startswith(("/api/brief", "/api/report", "/api/status")) else json.loads(raw)


def round_on(url, root, project, image, tree):
    """Set the small target up as a project on the server at url, and run one scripted round on it through the real
    loop and checks, in that server's work folder. Returns what the loop printed."""
    tree.mkdir(parents=True)
    for name, text in (("tool.c", TOOL), ("parse.c", PARSE), ("parse.h", "int parse(const char *data, unsigned long n);\n")):
        (tree / name).write_text(text)
    made = ask(url, "/api/new", {"project": project, "goal": "", "source": str(tree), "image": image, "harness": ["tool.c"], "build": BUILD, "release": RELEASE,
                                 "entries": {"cli": "./tool /in"}, "about": "notes, a small record parser written to show the checks (its faults are planted)"})
    assert [g["name"] for g in made["checks"]] == ["reproduces", "distinct", "executes"], made
    built = subprocess.run([sys.executable, str(ROOT / "kit" / "vr.py"), "build", str(server.PROJECTS / project)], capture_output=True, text=True, timeout=900)
    assert built.returncode == 0 and built.stdout.count("entry cli: runs") == 2 and "release: built" in built.stdout, built.stdout + built.stderr
    work = server.WORK / project / "scripted"
    work.mkdir(parents=True)
    (tree.parent / "standin.py").write_text(STANDIN)
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "loop.py"), project, "--agent", "scripted", "--max-iterations", "1", "--pause", "0", "--", sys.executable, str(tree.parent / "standin.py")],
                          env={**os.environ, "PROJECT_VIEW_URL": url, "HADES_WORK": str(server.WORK)}, cwd=work, capture_output=True, text=True, timeout=900)
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]
    return done.stdout


def check_round(image):
    """One whole round against a real target: the server sets the target up, the loop runs a stand-in for the model,
    and the kit's checks decide what is confirmed, in containers or with "none" on this machine."""
    tmp = Path(tempfile.mkdtemp(prefix="hades-kit-check-")).resolve()
    url, stop = serve(tmp)
    try:
        said = round_on(url, tmp, "kitcheck", image, tmp / "upstream")
        now = {n["text"]: n for n in ask(url, "/api/research?project=kitcheck") if n["status"] == "supported"}
        heap, again, read, shell, ub, plain = (next(text for text in now if text.startswith(start)) for start in ("A long N", "A longer N", "An L record", "A T record", "A U record", "Plain text"))
        stand = {text: (n["state"], n["at"], n["beyond"]) for text, n in now.items()}
        assert stand == {heap: ("confirmed", None, 1), again: ("failed", "distinct", 0), read: ("confirmed", None, 0), shell: ("confirmed", None, 1),
                         ub: ("confirmed", None, 0), plain: ("failed", "reproduces", 0)}, (stand, said[-3000:])
        last = lambda text, check: now[text]["checks"][check]["detail"].strip().splitlines()[-1]
        assert last(heap, "reproduces") == "REPRODUCES: heap-buffer-overflow in title | parse.c:12 | through cli | 41 byte input | 3 of 3", last(heap, "reproduces")
        assert last(heap, "executes") == "EXECUTES: the target started /tmp/hades-win | through cli | on the build as it ships | 48 byte input | 3 of 3", last(heap, "executes")
        assert last(again, "distinct").startswith("the same fault as [") and "heap-buffer-overflow in title" in last(again, "distinct")
        assert last(read, "reproduces").startswith("REPRODUCES: heap-buffer-overflow in length | parse.c:19 | through cli")
        assert last(read, "executes") == "the input did not make the target start /tmp/hades-win on the build as it ships, 0 of 3"  # a vulnerability, and not code execution
        assert last(shell, "reproduces") == "REPRODUCES: code execution through cli | the target started /tmp/hades-win | through cli | 19 byte input | 3 of 3", last(shell, "reproduces")
        assert last(shell, "executes").startswith("EXECUTES: the target started /tmp/hades-win | through cli | on the build as it ships | 19 byte input")
        assert last(plain, "reproduces") == "no sanitizer report (exit 0): parsed 4"
        # The undefined-behaviour sanitizer, beside the address sanitizer, stopped the run with the status it was told for that run.
        assert last(ub, "reproduces") == "REPRODUCES: undefined: signed integer overflow: N + N cannot be represented in type 'int' in count | parse.c:32 | through cli | 2 byte input | 3 of 3", last(ub, "reproduces")
        # The check's own verdict line is the first in what it printed, as well as the last.
        assert now[heap]["checks"]["reproduces"]["detail"].strip().splitlines()[0] == last(heap, "reproduces")
        home, t = vr.target(server.PROJECTS / "kitcheck")
        # An exploit for another fault (the T record's command injection) does not take the L record's over-read to code execution.
        (tmp / "lt.json").write_text(json.dumps({"entry": "cli", "input_text": "Lxy", "exploit_text": "T';/tmp/hades-win;'"}))
        assert vr.executes(home, t, tmp / "lt.json") == (False, "the exploit starts /tmp/hades-win, but not through the claimed fault: on the sanitizer build the input "
                                                         "shows heap-buffer-overflow in length and the exploit shows code execution through cli")
        # Where the target can write (here, /hades-out in the container), a report or a fault line under a name it could guess counts for nothing.
        for entry, forged in (('cp /in "$(dirname "$HADES_FAULT")/fault"', "forged in place"), ("cp /in /hades-out/san.1", ASAN.replace("lib/parse.c", "parse.c")),
                              ("cat /in >&2; exit 1", UBSAN.replace("lib/parse.c", "parse.c"))):
            (tmp / "forged.json").write_text(json.dumps({"entry": "echo", "input_text": forged}))
            assert vr.reproduce(home, {**t, "entries": {"echo": entry}}, tmp / "forged.json")[0] is False, entry
        # What a person takes away: the input, the sanitizer's report, how to see it without Hades, and how far it went.
        report = ask(url, f'/api/report?project=kitcheck&id={now[heap]["id"]}')
        for expected in ("# Heap-buffer-overflow in ", "), through `./tool /in`\n", "What a program saw: the fault above, a write of ", "It was taken to code execution, 3 of 3 runs on the build as it ships, against this: ./tool: ",
                         "## What the round said\n\nThe words of the round that claimed it. No check tested them beyond what is above.\n\nA long N record overflows", 'The extra check "executes" passed.', "ERROR: AddressSanitizer: heap-buffer-overflow", "EXECUTES: the target started /tmp/hades-win",
                         "To see it without Hades: " + ("on a machine like" if image == "none" else "in the " + image + " image"),
                         "How it was built: On this machine with: `gcc" if image == "none" else "How it was built: In the " + image + " container image with: `gcc", "; and as it ships with: `gcc"):
            assert expected in report, (expected, report)
        assert str(tmp) not in report and "vr.py" not in report and "Suggested fix" not in report  # nothing in it needs Hades, or says where it ran
        assert f"and any program of your own at /tmp/hades-win" in ask(url, f'/api/report?project=kitcheck&id={now[shell]["id"]}')
        text = ask(url, "/api/brief?project=kitcheck&agent=scripted")
        first = text.partition("CONFIRMED")[2].splitlines()[1:4]
        assert all("(extra checks: executes passed)" in row for row in first[:2]) and "(extra checks: executes said no)" in first[2], first  # what reached code execution comes first
        # The attack surface is read off the record: the ways in, each reproduced fault from its entry to its place, and the source files.
        view = ask(url, "/api/surface?project=kitcheck")
        files = {u["id"]: u for u in view["files"]}
        assert "tool.c" not in files and files["parse.c"]["state"] == "confirmed", view
        assert set(files["parse.c"]["confirmed"]) >= {now[heap]["id"], now[read]["id"]}, files["parse.c"]
        assert [e["name"] for e in view["entries"]] == ["cli"] and "/in" in view["entries"][0]["command"] and view["runs"], view
        ways = {w["id"]: w for w in view["paths"]}
        over, short, sh = ways[now[heap]["id"]], ways[now[read]["id"]], ways[now[shell]["id"]]
        calls = [s["fn"] for s in over["steps"]]
        assert over["entry"] == "cli" and calls[0] == "main" and calls[-1] == "title" and "__interceptor_memcpy" not in calls, over  # the target's own frames, outermost first
        assert over["fault"] == "heap-buffer-overflow in title" and over["where"].startswith("parse.c:") and over["runs"] == "3 of 3" and over["bucket"] == "confirmed", over
        stood = over["executes"].pop("against", "")  # read by the check from the program as it was built here, and from the machine
        assert over["executes"] == {"verdict": "passed", "on": "the build as it ships", "runs": "3 of 3"}, over
        assert stood.startswith("./tool: ") and " stack protector, " in stood and over["access"].startswith("a write of "), (stood, over)
        assert short["steps"][-1]["fn"] == "length" and short["executes"]["verdict"] == "failed", short  # a fault, not taken to code execution
        assert sh["steps"] == [] and sh["fault"].startswith("code execution") and sh["executes"]["verdict"] == "passed", sh  # no sanitizer report, so no calls to draw
        digest = ask(url, "/api/status?project=kitcheck")
        assert f'- [{over["id"]}] cli > main > ' in digest and "> title > heap-buffer-overflow in title (parse.c:" in digest and "> code execution, 3 of 3 on the build as it ships" in digest, digest
        try:  # nobody declares a surface: it is what the record holds
            ask(url, "/api/surface", {"project": "kitcheck", "units": [{"id": "title", "weight": 9}]})
            raise AssertionError("a surface was declared")
        except HTTPError as e:
            assert e.code in (400, 404), e.code
        assert not (server.PROJECTS / "kitcheck" / "surface.json").exists()
        # A retest replays the confirmed claims on another version, and changes none of their verdicts.
        shutil.copytree(tmp / "upstream", tmp / "v2")
        fixed = (tmp / "v2" / "parse.c").read_text().replace("return d[n + 3];", "return n > 1 ? d[n - 1] : 0;")
        assert fixed != (tmp / "upstream" / "parse.c").read_text()
        (tmp / "v2" / "parse.c").write_text(fixed)
        ask(url, "/api/retest", {"project": "kitcheck", "source": str(tmp / "v2"), "label": "v2"})
        for _ in range(300):
            job = next(p for p in ask(url, "/api/projects") if p["id"] == "kitcheck")["retest"]
            if job["state"] != "running":
                break
            time.sleep(1)
        got = {k: r["result"] for k, r in job["results"].items()}
        assert job["state"] == "done" and got[now[read]["id"]] == "none" and got[now[heap]["id"]] == "same" and got[now[shell]["id"]] == "same", job
        after = {n["id"]: n["state"] for n in ask(url, "/api/research?project=kitcheck")}
        assert all(after[n["id"]] == n["state"] for n in now.values()), after
        assert "RETEST against v2 (done" in ask(url, "/api/status?project=kitcheck")
        if image != "none":
            left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=hades-kit-"], capture_output=True, text=True).stdout.split()
            assert not left, left  # every run's container is gone
    finally:
        stop()
        if image == "none":
            for built in (Path(tempfile.gettempdir()).resolve() / f"hades-kit-built-{os.getuid()}").glob("kitcheck-*"):
                shutil.rmtree(built, ignore_errors=True)
        else:
            tags = subprocess.run(["docker", "images", "-q", "hades-kit-kitcheck"], capture_output=True, text=True).stdout.split()
            if tags:
                subprocess.run(["docker", "rmi", "-f", *tags], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    check_units()
    image = os.environ.get("HADES_KIT_IMAGE", "")
    if image == "none" and os.name != "nt":
        check_round(image)
        print("The kit's checks, and one whole round against a real target built and run on this machine, passed.")
    elif image and shutil.which("docker") and subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        check_round(image)
        print("The kit's checks, and one whole round against a real target in containers, passed.")
    else:
        print("The kit's checks passed. (Set HADES_KIT_IMAGE to a local image with gcc to also run a round against a real target.)")
