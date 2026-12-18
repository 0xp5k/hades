"""The functions a program defines and the functions it imports, read from its own tables (ELF, Mach-O, PE) with no
outside tool. Names stay as the tables hold them: C++ and Rust names stay mangled."""
import bisect
import struct

NAME = 200          # a name is cut to this many characters
MOST = 2_000_000    # symbols or names read from one table at most
STARTS = 200_000    # unnamed functions kept from one unwind table at most
ARM64 = 0x0100000C


def empty(fmt=""):
    return {"format": fmt, "symtab": False, "functions": [], "imports": []}


class Reader:
    """Reads pieces of a file by offset; a piece past its end is an error."""

    def __init__(self, f, base=0):
        f.seek(0, 2)
        self.f, self.base, self.end = f, base, f.tell()

    def at(self, off, n):
        off += self.base
        if off < 0 or n < 0 or off + n > self.end:
            raise ValueError("past the end")
        self.f.seek(off)
        return self.f.read(n)

    def cstr(self, off, most=4096):
        off += self.base
        if off < 0 or off >= self.end:
            raise ValueError("past the end")
        self.f.seek(off)
        return self.f.read(most).split(b"\0", 1)[0]


def text(raw):
    """A name as text. A table's name is the target's own bytes: anything but printable ASCII becomes '?', so a name
    is one word on one line wherever it is shown."""
    return "".join(c if "!" <= c <= "~" else "?" for c in raw.decode("ascii", "replace"))[:NAME]


def name_at(table, off):
    """The NUL-ended name at off in a string table held in memory, or ''."""
    if not 0 <= off < len(table):
        return ""
    end = table.find(b"\0", off)
    return text(table[off:end if end >= 0 else len(table)])


def unversioned(name):
    """A name without its ELF symbol version (foo@GLIBC_2.2.5, foo@@V1)."""
    return name.split("@", 1)[0] if "@" in name[1:] else name


def elf(r):
    out = empty("elf")
    ident = r.at(0, 16)
    wide, end = ident[4] == 2, "<" if ident[5] != 2 else ">"
    if ident[4] not in (1, 2):
        return out
    if wide:
        shoff, = struct.unpack(end + "Q", r.at(0x28, 8))
        shentsize, shnum, shstrndx = struct.unpack(end + "HHH", r.at(0x3A, 6))
    else:
        shoff, = struct.unpack(end + "I", r.at(0x20, 4))
        shentsize, shnum, shstrndx = struct.unpack(end + "HHH", r.at(0x2E, 6))
    if not shoff or not shnum or shentsize < (64 if wide else 40):
        return out
    sections, layout = [], []
    for i in range(shnum):
        raw = r.at(shoff + i * shentsize, 64 if wide else 40)
        if wide:
            nm, kind, flags, addr, off, size, link, _, _, entsize = struct.unpack(end + "IIQQQQIIQQ", raw)
        else:
            nm, kind, flags, addr, off, size, link, _, _, entsize = struct.unpack(end + "IIIIIIIIII", raw)
        sections.append((kind, off, size, link, entsize))
        layout.append((nm, flags, addr, off, size))
    functions, imports, at = {}, set(), {}
    one = 24 if wide else 16
    for kind, off, size, link, entsize in sections:
        if kind not in (2, 11) or link >= len(sections) or (entsize or one) < one:  # SHT_SYMTAB, SHT_DYNSYM
            continue
        try:
            n = min(size // (entsize or one), MOST)
            table = r.at(off, n * (entsize or one))
            _, soff, ssize, _, _ = sections[link]
            names = r.at(soff, min(ssize, 256 << 20))
        except ValueError:
            continue
        if kind == 2 and n > 1:
            out["symtab"] = True
        for i in range(n):
            raw = table[i * (entsize or one):i * (entsize or one) + one]
            if wide:
                nm, info, _, shndx, value, size_ = struct.unpack(end + "IBBHQQ", raw)
            else:
                nm, value, size_, info, _, shndx = struct.unpack(end + "IIIBBH", raw)
            typ, bind = info & 0xF, info >> 4
            name = unversioned(name_at(names, nm))
            if not name:
                continue
            if shndx != 0 and typ in (2, 10):  # STT_FUNC, STT_GNU_IFUNC, defined
                functions[name] = max(functions.get(name, 0), size_)
                at[value & ~1] = name
            elif shndx == 0 and kind == 11 and typ == 2 and bind in (1, 2):  # an undefined function, global or weak
                imports.add(name)
    out["functions"] = list(functions.items())
    out["imports"] = sorted(imports - set(functions))
    if not out["symtab"]:
        try:
            found = unwound(r, end, layout, shstrndx)
        except (ValueError, struct.error, IndexError):
            found = []
        out["starts"] = [x for x in found if x[0] not in at]
    return out


def unwound(r, end, layout, shstrndx):
    """The functions of a stripped ELF program, from the table its unwinder searches (.eh_frame_hdr): one row per
    function, as (address it starts at, bytes to the next start, its offset in the file), in address order. The
    stubs that call imports (.plt) are left out. Only the usual encoding of the table is read."""
    names = r.at(layout[shstrndx][3], min(layout[shstrndx][4], 1 << 20)) if shstrndx < len(layout) else b""
    named = [(name_at(names, nm), flags, addr, off, size) for nm, flags, addr, off, size in layout]
    hdr = next((x for x in named if x[0] == ".eh_frame_hdr"), None)
    code = sorted((addr, addr + size, addr - off) for name, flags, addr, off, size in named if flags & 4 and size and not name.startswith(".plt"))
    if not hdr or not code or hdr[4] < 12:
        return []
    _, _, base, off, size = hdr
    version, _, count_enc, table_enc = r.at(off, 4)
    if version != 1 or count_enc != 0x03 or table_enc != 0x3B:  # a 4-byte count, then 4-byte pairs from the table's own address
        return []
    count, = struct.unpack(end + "I", r.at(off + 8, 4))
    count = min(count, (size - 12) // 8, MOST)
    table = r.at(off + 12, 8 * count)
    starts = sorted(a for a in set(base + struct.unpack_from(end + "i", table, 8 * k)[0] for k in range(count)) if 0 <= a < 1 << 62)[:STARTS]
    ranges, last = [], 0  # sections of code that do not overlap, so a start is in one of them at most
    for lo, hi, delta in code:
        if lo >= last and hi < 1 << 62:
            ranges.append((lo, hi, delta))
            last = hi
    out = []
    for a, b in zip(starts, starts[1:] + [None]):
        k = bisect.bisect_right(ranges, (a, 1 << 70, 0)) - 1
        if k >= 0 and a < ranges[k][1]:
            out.append((a, min(b, ranges[k][1]) - a if b is not None else ranges[k][1] - a, a - ranges[k][2]))
    return out


def macho(r):
    """One Mach-O image read from r (its offsets are from r.base)."""
    magic = r.at(0, 4)
    end = "<" if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe") else ">"
    wide = magic in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf")
    out = empty("macho")
    ncmds, sizeofcmds = struct.unpack(end + "II", r.at(16, 8))
    at, symtab, code, sects = 32 if wide else 28, None, set(), [None]
    for _ in range(min(ncmds, 10000)):
        cmd, size = struct.unpack(end + "II", r.at(at, 8))
        if size < 8:
            break
        if cmd == 0x2:  # LC_SYMTAB
            symtab = struct.unpack(end + "IIII", r.at(at + 8, 16))
        elif cmd in (0x19, 0x1):  # LC_SEGMENT_64, LC_SEGMENT
            seg64 = cmd == 0x19
            nsects, = struct.unpack(end + "I", r.at(at + (64 if seg64 else 48), 4))
            first = at + (72 if seg64 else 56)
            for k in range(min(nsects, 255)):
                s = r.at(first + k * (80 if seg64 else 68), 80 if seg64 else 68)
                addr, length = struct.unpack(end + ("QQ" if seg64 else "II"), s[32:48 if seg64 else 40])
                flags, = struct.unpack(end + "I", s[64:68] if seg64 else s[56:60])
                sects.append((addr, addr + length))
                if flags & 0x80000400:  # S_ATTR_PURE_INSTRUCTIONS, S_ATTR_SOME_INSTRUCTIONS
                    code.add(len(sects) - 1)
        at += size
    if not symtab:
        return out
    symoff, nsyms, stroff, strsize = symtab
    one = 16 if wide else 12
    nsyms = min(nsyms, MOST)
    table, names = r.at(symoff, nsyms * one), r.at(stroff, min(strsize, 256 << 20))
    defined, imports = {}, set()
    for i in range(nsyms):
        raw = table[i * one:(i + 1) * one]
        strx, typ, sect, _, value = struct.unpack(end + ("IBBHQ" if wide else "IBBHI"), raw)
        if typ & 0xE0:  # N_STAB
            continue
        name = name_at(names, strx)
        name = name[1:] if name.startswith("_") else name
        if not name:
            continue
        inside = 0 < sect < len(sects) and sects[sect][0] <= value < sects[sect][1]
        if typ & 0x0E == 0x0E and (not code or sect in code and inside):  # N_SECT, in a section of code
            defined.setdefault(name, (value, sect))
            if not typ & 0x01:
                out["symtab"] = True
        elif typ & 0x0E == 0 and typ & 0x01 and value == 0:  # N_UNDF | N_EXT, not a common symbol
            imports.add(name)
    starts = sorted(set((v, s) for v, s in defined.values()))
    nxt = {}
    for (v, s), (w, t) in zip(starts, starts[1:] + [(None, None)]):
        nxt[(v, s)] = (w - v) if t == s else (sects[s][1] - v if 0 < s < len(sects) and sects[s] and sects[s][1] > v else 0)
    out["functions"] = [(name, nxt.get(vs, 0)) for name, vs in defined.items()]
    out["imports"] = sorted(imports - set(defined))
    return out


def pe(r):
    out = empty("pe")
    lfanew, = struct.unpack("<I", r.at(0x3C, 4))
    if r.at(lfanew, 4) != b"PE\0\0":
        return empty()
    _, nsects, _, _, _, optsize, _ = struct.unpack("<HHIIIHH", r.at(lfanew + 4, 20))
    opt = lfanew + 24
    plus = struct.unpack("<H", r.at(opt, 2))[0] == 0x20B
    count, = struct.unpack("<I", r.at(opt + (108 if plus else 92), 4))
    dirs = [struct.unpack("<II", r.at(opt + (112 if plus else 96) + 8 * k, 8)) for k in range(min(count, 2))]
    sects = []
    for k in range(min(nsects, 96)):
        vsize, vaddr, rawsize, rawptr = struct.unpack("<IIII", r.at(opt + optsize + 40 * k + 8, 16))
        sects.append((vaddr, max(vsize, rawsize), rawptr))

    def off(rva):
        for vaddr, size, rawptr in sects:
            if vaddr <= rva < vaddr + size:
                return rva - vaddr + rawptr
        raise ValueError("an address in no section")

    functions, imports = set(), set()
    if dirs and dirs[0][0]:
        try:
            e = struct.unpack("<IIHHIIIIIII", r.at(off(dirs[0][0]), 40))
            nnames, names = min(e[7], MOST), e[9]
            table = r.at(off(names), 4 * nnames) if nnames else b""
            for k in range(nnames):
                try:
                    functions.add(text(r.cstr(off(struct.unpack_from("<I", table, 4 * k)[0]))))
                except ValueError:
                    continue
        except ValueError:
            pass
    if len(dirs) > 1 and dirs[1][0]:
        try:
            at = off(dirs[1][0])
            for k in range(4096):
                oft, _, _, dll, ft = struct.unpack("<IIIII", r.at(at + 20 * k, 20))
                if not (oft or dll or ft):
                    break
                try:
                    lib = text(r.cstr(off(dll)))
                    thunks, step = off(oft or ft), 8 if plus else 4
                except ValueError:
                    continue
                for j in range(65536):
                    v, = struct.unpack("<Q" if plus else "<I", r.at(thunks + step * j, step))
                    if not v:
                        break
                    if v >> (63 if plus else 31):
                        imports.add("%s#%d" % (lib, v & 0xFFFF))
                    else:
                        try:
                            imports.add(text(r.cstr(off(v & 0x7FFFFFFF) + 2)))
                        except ValueError:
                            pass
        except ValueError:
            pass
    out["functions"] = [(n, 0) for n in functions if n]
    out["imports"] = sorted(n for n in imports if n)
    return out


def read_symbols(path):
    """{"format": "elf", "macho", "pe" or "", "symtab": whether a full symbol table was there, "functions": [(name,
    size in bytes, 0 where unknown)], "imports": [name], and for an ELF program with no symbol table "starts": [(address,
    size, offset in the file)] of the functions its unwind table lists that have no name}. Never raises: what cannot be read is left empty."""
    try:
        with open(str(path), "rb") as f:
            r = Reader(f)
            head = r.at(0, 4) if r.end >= 4 else b""
            fmt = "elf" if head == b"\x7fELF" else "pe" if head[:2] == b"MZ" else \
                "macho" if head in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf") else ""
            try:
                if fmt == "elf":
                    return elf(r)
                if fmt == "pe":
                    return pe(r)
                if head in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):  # fat: the arm64 slice, else the first
                    wide = head == b"\xca\xfe\xba\xbf"
                    n, = struct.unpack(">I", r.at(4, 4))
                    if not 0 < n <= 30:  # a Java class file starts the same way
                        return empty()
                    arches = []
                    for k in range(n):
                        if wide:
                            cpu, _, o, _ = struct.unpack(">iiQQ", r.at(8 + 32 * k, 24))
                        else:
                            cpu, _, o, _ = struct.unpack(">iiII", r.at(8 + 20 * k, 16))
                        arches.append((cpu, o))
                    o = next((o for cpu, o in arches if cpu == ARM64), arches[0][1])
                    return macho(Reader(f, o))
                if fmt == "macho":
                    return macho(r)
            except (ValueError, struct.error, IndexError):
                return empty(fmt)
            return empty(fmt)
    except Exception:
        return empty()
