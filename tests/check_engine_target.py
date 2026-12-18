#!/usr/bin/env python3
"""Making a task from a source tree or a folder of programs: which files are the target's own, target.json as kit/vr.py's target() accepts it,
the seeded assets, a tree of programs with no source, refusals, and the TARGET and artifact texts of a brief.

  python3 tests/check_engine_target.py
"""
import importlib.util
import json
import os
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine import target  # noqa: E402
from engine.graph import Graph  # noqa: E402

spec = importlib.util.spec_from_file_location("vr_under_test", str(ROOT / "kit" / "vr.py"))
vr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vr)

ADVICE = ("should", "try to", "make sure", "remember")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def refused(tasks, data, words):
    try:
        target.new_task(tasks, data)
    except ValueError as e:
        assert words in str(e), (words, str(e))
        return
    raise AssertionError("no refusal for %r" % data)


def elf64():
    """An ELF64 program defining parse (100 bytes) and main (50) in .symtab and importing recv and memcpy in .dynsym."""
    sym = lambda name, info, shndx, value, size: struct.pack("<IBBHQQ", name, info, 0, shndx, value, size)
    strtab, dynstr = b"\0parse\0main\0", b"\0recv\0memcpy@GLIBC_2.14\0"
    symtab = sym(0, 0, 0, 0, 0) + sym(1, 0x12, 5, 0x1000, 100) + sym(7, 0x12, 5, 0x1100, 50)
    dynsym = sym(0, 0, 0, 0, 0) + sym(1, 0x12, 0, 0, 0) + sym(6, 0x12, 0, 0, 0)
    blobs, offs, at = [symtab, strtab, dynsym, dynstr], [], 64
    for b in blobs:
        offs.append(at)
        at += len(b)
    sh = lambda kind, off, size, link, entsize: struct.pack("<IIQQQQIIQQ", 0, kind, 0, 0, off, size, link, 0, 0, entsize)
    shdrs = sh(0, 0, 0, 0, 0) + sh(2, offs[0], len(symtab), 2, 24) + sh(3, offs[1], len(strtab), 0, 0) \
        + sh(11, offs[2], len(dynsym), 4, 24) + sh(3, offs[3], len(dynstr), 0, 0) + sh(1, 0, 0, 0, 0)
    head = b"\x7fELF\x02\x01\x01" + b"\0" * 9 + struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 0, at, 0, 64, 0, 0, 64, 6, 0)
    return head + b"".join(blobs) + shdrs


def stripped64(extra=0):
    """A stripped ELF64 program: .text holds functions at 0x1000 and 0x1100, .plt one stub at 0x2000, and
    .eh_frame_hdr lists all three; extra more sections cover .text again."""
    names = b"\0.text\0.plt\0.eh_frame_hdr\0.shstrtab\0"
    hdr = bytes([1, 0x1B, 0x03, 0x3B]) + struct.pack("<iI", 0, 3) + b"".join(struct.pack("<ii", a - 0x3000, 0) for a in (0x1000, 0x1100, 0x2000))
    sh = lambda name, kind, flags, addr, off, size: struct.pack("<IIQQQQIIQQ", name, kind, flags, addr, off, size, 0, 0, 0, 0)
    shdrs = sh(0, 0, 0, 0, 0, 0) + sh(1, 1, 6, 0x1000, 0, 0x300) + sh(7, 1, 6, 0x2000, 0, 0x20) + sh(12, 1, 2, 0x3000, 64, len(hdr)) \
        + sh(26, 3, 0, 0, 64 + len(hdr), len(names)) + sh(1, 1, 6, 0x1000, 0, 0x300) * extra
    head = b"\x7fELF\x02\x01\x01" + b"\0" * 9 + struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 0, 64 + len(hdr) + len(names), 0, 64, 0, 0, 64, 5 + extra, 4)
    return head + hdr + names + shdrs


def macho64():
    """An arm64 Mach-O program with parse (exported) and main (local) in __text, importing recv and memcpy."""
    names = b"\0_parse\0_main\0_recv\0_memcpy\0"
    nl = lambda strx, typ, sect, value: struct.pack("<IBBHQ", strx, typ, sect, 0, value)
    syms = nl(1, 0x0F, 1, 0x100001000) + nl(8, 0x0E, 1, 0x100001100) + nl(14, 0x01, 0, 0) + nl(20, 0x01, 0, 0)
    seg = struct.pack("<II16sQQQQiiII", 0x19, 152, b"__TEXT", 0x100000000, 0x2000, 0, 0, 5, 5, 1, 0) \
        + struct.pack("<16s16sQQIIIIIIII", b"__text", b"__TEXT", 0x100001000, 0x200, 0, 0, 0, 0, 0x80000400, 0, 0, 0)
    symoff = 32 + 152 + 24
    lc = struct.pack("<IIIIII", 2, 24, symoff, 4, symoff + len(syms), len(names))
    head = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 2, 152 + 24, 0, 0)
    return head + seg + lc + syms + names


def check(tmp):
    tree, tasks = tmp / "tree", tmp / "tasks"
    lines = lambda n: "".join("int x%d;\n" % i for i in range(n))
    write(tree / "src" / "parse.c", lines(120))
    write(tree / "src" / "util.h", lines(60))
    write(tree / "src" / "tiny.c", lines(10))           # under 50 lines
    write(tree / "tests" / "test_parse.c", lines(200))  # tests
    write(tree / "docs" / "example.c", lines(200))      # docs
    write(tree / ".hidden" / "x.c", lines(200))         # hidden
    write(tree / "fuzz.c", lines(80))                   # a harness file
    write(tree / "README.md", lines(300))               # not source
    write(tree / ".git" / "HEAD", "ref: refs/heads/main\n")
    data = {"task": "demo", "goal": "Find a heap fault.", "rules": "exclude: src/util.h", "source": str(tree),
            "build": "make CFLAGS='-g -fsanitize=address'", "entries": {"cli": "./tool /in", "lib": "./fuzz /in"},
            "harness": ["fuzz.c"], "release": "make", "about": "demo 1.0, a parser", "upstream": "example.org/demo",
            "seconds": 30, "max_bytes": 4096, "written": "/tmp/hades-made", "settings": {"workers": 2}}
    made = target.new_task(tasks, data)
    home = tasks / "demo"
    assert made["task"] == "demo" and made["folder"] == str(home.resolve()) and made["entries"] == 2 and made["files"] == 2, made
    assert made["command"].endswith(os.path.join("kit", "vr.py") + " build " + str(home.resolve())) and made["command"].startswith(sys.executable), made
    assert (home / "src" / "src" / "parse.c").is_file() and not (home / "src" / ".git").exists()
    assert (home / "runs").is_dir() and (home / "work").is_dir()

    # target.json: only keys the kit knows, and the kit accepts it.
    spec = json.loads((home / "target.json").read_text())
    known = {"image", "source", "build", "release", "entries", "harness", "remote", "system", "reset", "as", "lab", "lab_reset",
             "program", "crashes", "written", "secret", "privilege", "seconds", "max_bytes"}
    assert set(spec) <= known and spec["source"] == "src" and spec["image"] == "gcc:14" and spec["harness"] == ["fuzz.c"], spec
    _, t = vr.target(home)
    assert t["entries"] == data["entries"] and t["seconds"] == 30 and t["max_bytes"] == 4096 and t["written"] == "/tmp/hades-made"

    info = json.loads((home / "task.json").read_text())
    assert info["goal"] == "Find a heap fault." and info["rules"] == "exclude: src/util.h" and info["about"] == "demo 1.0, a parser"
    assert info["settings"]["workers"] == 2 and info["settings"]["recipe"] == "claude" and info["checks"] == target.kit_checks()
    assert [c["name"] for c in info["checks"]] == ["reproduces", "distinct", "executes"] and info["checks"][2]["required"] is False

    # The seeded graph: the goal, both entries, the target's own files with their lines, util.h out of scope.
    g = Graph(home / "graph.db")
    goals = g.nodes("goal")
    assert len(goals) == 1 and goals[0]["text"] == "Find a heap fault." and goals[0]["status"] == "open"
    assets = {a["key"]: a for a in g.assets()}
    assert set(assets) == {"entry:cli", "entry:lib", "file:src/parse.c", "file:src/util.h"}, sorted(assets)
    assert assets["file:src/parse.c"]["lines"] == 120 and assets["file:src/util.h"]["in_scope"] == 0
    assert g.coverage() == {"entry": [0, 2], "file": [0, 1], "function": [0, 0]}, g.coverage()

    # The texts of a brief.
    text, art = target.target_text(home), target.artifact_text(home)
    for words in ("demo 1.0, a parser (example.org/demo)", "- cli: `./tool /in`", "- lib: `./fuzz /in`", "at most 4,096 bytes, and 30 s",
                  "any file of the tree but fuzz.c", "/tmp/hades-made", "Code execution is the target starting /tmp/hades-win",
                  "Built in the gcc:14 container image with: `make CFLAGS='-g -fsanitize=address'`; and as it ships with: `make`",
                  "vr.py build " + str(home.resolve())):
        assert words in text, (words, text)
    assert art.startswith('a JSON file: {"entry": "cli|lib", "input_hex": "..."}') and "start /tmp/hades-win;" in art, art
    for t_ in (text, art):
        assert not any(w in t_.lower() for w in ADVICE), t_

    # A tree with no source: one file asset per program, the kit's build placeholder, crashes in the text.
    bins = tmp / "bins"
    write(bins / "bin" / "tool", "")
    (bins / "bin" / "tool").write_bytes(b"\x7fELF" + b"\0" * 400)
    (bins / "lib.so").write_bytes(b"\x7fELF" + b"\0" * 100)
    write(bins / "notes.txt", lines(100))
    made = target.new_task(tasks, {"task": "bins", "goal": "g", "source": str(bins), "crashes": True, "entries": {"tool": "./bin/tool /in"}})
    assert made["files"] == 2, made
    home = tasks / "bins"
    _, t = vr.target(home)
    assert t["crashes"] is True and t["build"] == "true"
    assert [a["key"] for a in Graph(home / "graph.db").assets(kind="file")] == ["file:bin/tool", "file:lib.so"]
    assert "dying of a fault signal" in target.target_text(home)
    told = target.target_text(home) + target.artifact_text(home)  # no sanitizer is spoken of where there is none
    assert "sanitizer build" not in told and "sanitizer report" not in told and "Nothing is built" in told and "same signal at the same place" in told
    # A worker whose intent derives from a finding is given that finding: its artifact and what reproduces printed.
    from engine import briefs
    g = Graph(home / "graph.db")
    i = g.add_intent("find it", "p1")
    f = g.add_finding("it faults", "w1", i, "/w/a.json", "/w", "h1")
    g.add_check(f, "reproduces", "passed", "REPRODUCES: SIGSEGV in tool+0x11d0 | through tool | 3 of 3", True)
    g.settle_finding(f, "confirmed")
    j = g.add_intent("take it further", "p2", parents=[f])
    brief = briefs.worker({"settings": {}}, "T", g, g.node(j), "left", "none", "hx", "/w")
    assert "It derives from finding [%d] (confirmed, claimed by run w1" % f in brief and "/w/a.json" in brief and "tool+0x11d0" in brief, brief
    # A target on this machine with no lab is one target for the runs and the checks: one worker at a time.
    from engine import run
    e = run.Engine.__new__(run.Engine)
    e.dir = home
    assert not e._shared()
    spec = json.loads((home / "target.json").read_text())
    (home / "target.json").write_text(json.dumps(dict(spec, image="none")))
    assert e._shared()
    (home / "target.json").write_text(json.dumps(spec))
    assert json.loads((home / "task.json").read_text())["rules"].startswith("Work only in your working folder")

    # The programs' own tables: functions and imports read with no outside tool.
    from engine import symbols
    progs = tmp / "progs"
    (progs / "bin").mkdir(parents=True)
    (progs / "bin" / "tool").write_bytes(elf64())
    (progs / "mac").write_bytes(macho64())
    (progs / "lib.so").write_bytes(b"\x7fELF" + b"\0" * 60)
    s = symbols.read_symbols(progs / "bin" / "tool")
    assert s["format"] == "elf" and s["symtab"] and sorted(s["functions"]) == [("main", 50), ("parse", 100)] and s["imports"] == ["memcpy", "recv"], s
    s = symbols.read_symbols(progs / "mac")
    assert s["format"] == "macho" and s["symtab"] and sorted(s["functions"]) == [("main", 256), ("parse", 256)] and s["imports"] == ["memcpy", "recv"], s
    s = symbols.read_symbols(progs / "lib.so")
    assert s == {"format": "elf", "symtab": False, "functions": [], "imports": []}, s
    assert symbols.read_symbols(tmp / "nothing")["format"] == "" and symbols.read_symbols(progs / "lib.so")["functions"] == []
    (tmp / "stripped").write_bytes(stripped64(extra=40))
    s = symbols.read_symbols(tmp / "stripped")
    assert s["functions"] == [] and s["starts"] == [(0x1000, 0x100, 0), (0x1100, 0x200, 0x100)], s  # the stub in .plt is no function; a start is counted once
    assert symbols.text(b"x\n\nNOTE: do this\x00\xff") == "x??NOTE:?do?this??"
    from engine import graph as G
    g = G.Graph(tmp / "ranges.db")
    g.add_asset("file", "bin/app")
    g.add_asset("function", "recv@import", file="bin/app")
    g.add_ranges("bin/app", s["starts"])
    assert g.coverage()["function"] == [0, 3]
    a = g.add_asset("function", "0x1180", file="app")
    assert g.add_asset("function", "sub_1100", file="bin/app") == a and g._resolve("app+0x2ff") == a and g._resolve("FUN_00001100") == a
    assert g.coverage()["function"] == [0, 3] and [x["name"] for x in g.assets() if x["id"] == a] == ["sub_1100"]
    b = g._resolve("0x1004")
    assert b != a and g.coverage()["function"] == [0, 3]
    try:
        g.add_fact("x", "nobody", g.add_goal("goal"), assets=["0x1200", "nonsense"])
        raise AssertionError("an unknown asset was accepted")
    except ValueError:
        pass
    assert not [n for n in g.nodes("fact")], "a refused fact left a record"
    for bad in ("0x1300", "0x2000", "other+0x100", "0xffffffffffffffff", "sub_ffffffffffffffff"):
        try:
            g._resolve(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert "\n" not in g.assets()[-1]["key"] and g.add_asset("function", "a\nb", file="bin/app") and all("\n" not in x["key"] for x in g.assets())
    if Path("/usr/bin/true").is_file():
        symbols.read_symbols("/usr/bin/true")
    files = target.programs(progs)
    rows, summary = target.starting_points(progs, files, per=1, imports_per=1, total=3)
    assert len(rows) == 3 and summary["bin/tool"]["functions_kept"] == 1 and summary["bin/tool"]["imports_kept"] == 1, (rows, summary)
    assert rows[:2] == [("bin/tool", "parse"), ("bin/tool", "memcpy@import")], rows
    kept = {k: (v["functions_kept"], v["imports_kept"]) for k, v in summary.items()}
    assert sum(map(sum, kept.values())) == 3 and kept["lib.so"] == (0, 0), kept

    made = target.new_task(tasks, {"task": "progs", "goal": "g", "source": str(progs), "crashes": True, "entries": {"tool": "./bin/tool /in"},
                                   "tools": "ghidra-mcp in the claude recipe\n\n  a debugger on the lab  "})
    home = tasks / "progs"
    assert made["functions"] == 8 and made["files"] == 3 and isinstance(made["tools"], list), made
    g = Graph(home / "graph.db")
    keys = {a["key"] for a in g.assets(kind="function")}
    assert {"function:bin/tool:parse", "function:bin/tool:recv@import", "function:mac:main", "function:mac:memcpy@import"} <= keys and len(keys) == 8, keys
    info = json.loads((home / "task.json").read_text())
    assert info["nosource"] is True and info["tools"]["declared"] == ["ghidra-mcp in the claude recipe", "a debugger on the lab"], info["tools"]
    assert info["tools"]["checked"] > 0 and isinstance(info["tools"]["found"], list)
    assert info["symbols"]["bin/tool"] == {"format": "elf", "symtab": True, "functions": 2, "functions_kept": 2, "imports": 2, "imports_kept": 2}, info["symbols"]
    assert (home / "shared" / "db").is_dir() and (home / "shared" / "notes" / "bin" / "tool.md").read_text().startswith("# bin/tool\n")
    told = target.target_text(home)
    for words in ("programs with no source, the folder your working folder starts as a copy of", "hx assets --match PROGRAM; imports end in @import",
                  "bin/tool 2 functions, 2 imports", "lib.so no symbol table, 0 functions, 0 imports"):
        assert words in told, (words, told)
    assert "source tree" not in told and not any(w in told.lower() for w in ADVICE), told
    sealed = target.seal(home)
    (home / "shared" / "notes" / "bin" / "tool.md").write_text("# bin/tool\nparse reads a length\n")
    (home / "shared" / "db" / "tool.gpr").write_bytes(b"x")
    assert target.seal(home) == sealed

    deep = tmp / "deep"
    for rel in ("bin/tool", "usr/bin/tool"):  # one path ends the other: each keeps its own functions
        (deep / rel).parent.mkdir(parents=True, exist_ok=True)
        (deep / rel).write_bytes(elf64())
    made = target.new_task(tasks, {"task": "deep", "goal": "g", "source": str(deep), "crashes": True, "entries": {"tool": "./bin/tool /in"}})
    keys = {a["key"] for a in Graph(tasks / "deep" / "graph.db").assets(kind="function")}
    assert made["functions"] == 8 and "function:bin/tool:parse" in keys and "function:usr/bin/tool:parse" in keys, (made, keys)

    # A source task: shared/ with an empty notes/, no programs, the source wording.
    info = json.loads((tasks / "demo" / "task.json").read_text())
    assert info["nosource"] is False and info["symbols"] == {} and info["tools"]["declared"] == []
    assert (tasks / "demo" / "shared" / "db").is_dir() and not list((tasks / "demo" / "shared" / "notes").iterdir())
    assert "programs with no source" not in target.target_text(tasks / "demo")

    # The tools found: a command counts when its version command exits 0, Ghidra by its file.
    bindir, ghidra = tmp / "path", tmp / "ghidra_11"
    for name, code in (("objdump", 0), ("gdb", 69)):
        if os.name == "nt":  # a command there is a file Windows itself runs
            write(bindir / (name + ".cmd"), "@echo %s 1.0\r\n@exit /b %d\r\n" % (name, code))
            continue
        write(bindir / name, "#!/bin/sh\necho %s 1.0\nexit %d\n" % (name, code))
        os.chmod(str(bindir / name), 0o755)
    write(ghidra / "support" / "analyzeHeadless", "")
    apps, target.APPS = target.APPS, []
    try:
        found = target.detect_tools({"PATH": str(bindir), "GHIDRA_INSTALL_DIR": str(ghidra)})
    finally:
        target.APPS = apps
    assert [(t["name"], t["kind"]) for t in found] == [("ghidra", "decompiler"), ("objdump", "disassembler")], found
    assert found[1]["version"] == "objdump 1.0" and found[0]["path"] == str(ghidra / "support" / "analyzeHeadless"), found
    assert target.declared_tools("a\n\nb\n") == ["a", "b"] and target.declared_tools(None) == [] and target.declared_tools([" x "]) == ["x"]
    for bad in (["t%d" % i for i in range(13)], ["x" * 201], [3], {"a": 1}):
        try:
            target.declared_tools(bad)
        except ValueError as e:
            assert "up to 12 tools" in str(e)
        else:
            raise AssertionError(bad)

    # Refusals, and nothing left behind by one.
    refused(tasks, dict(data), "exists")
    refused(tasks, dict(data, task="a/b"), "task is an id")
    refused(tasks, dict(data, task="x1", source="relative"), "full path")
    refused(tasks, dict(data, task="x2", entries={"cli": "./tool"}), "/in")
    refused(tasks, dict(data, task="x3", build=""), "build")
    refused(tasks, dict(data, task="x4", harness=["nope.c"]), "harness")
    refused(tasks, dict(data, task="x5", remote="user@vm"), '"remote" goes with "image": "none"')  # the kit's own check
    refused(tasks, dict(data, task="x6", tools=["t%d" % i for i in range(13)]), "up to 12 tools")
    assert sorted(p.name for p in tasks.iterdir()) == ["bins", "deep", "demo", "progs"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(**({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {})) as folder:  # Windows keeps an open graph.db
        check(Path(folder))
    print("Engine target: own files picked by the surface rule, target.json accepted by kit/vr.py, assets seeded, programs for a tree with no source, the functions and imports of ELF and Mach-O programs, the tools found and declared, shared/, 8 refusals, and the brief's two texts passed.")
