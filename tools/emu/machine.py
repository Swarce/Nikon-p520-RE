"""The emulated camera: loads the main-app RAM image into Unicorn, attaches coach_core.c and
gives device models a small API. See docs/EMULATOR.md."""
import bisect, ctypes, os, re, struct, subprocess, sys, tempfile, collections
from unicorn import *
from unicorn.unicorn_const import *
from unicorn.mips_const import *

UNICORN = os.path.dirname(sys.modules["unicorn"].__file__)
HERE = os.path.dirname(os.path.abspath(__file__))
DRAM_PA, STUB_PA, SHADOW_PA = 0x40000000, 0x2fffd000, 0x2ffff000
REG = {n: globals()["UC_MIPS_REG_" + n] for n in
       "ZERO AT V0 V1 A0 A1 A2 A3 T0 T1 T2 T3 T4 T5 T6 T7 S0 S1 S2 S3 S4 S5 S6 S7 T8 T9 K0 K1 GP SP FP RA PC HI LO".split()}
IO_CB = ctypes.CFUNCTYPE(None, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
EV_CB = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32)

def build_core():
    """Compile coach_core.c next to the Unicorn library Python uses (cached by source mtime)."""
    src, u = os.path.join(HERE, "coach_core.c"), UNICORN
    lib = [f for f in os.listdir(os.path.join(u, "lib")) if f.startswith("libunicorn") and not f.endswith(".a")][0]
    out = os.path.join(tempfile.gettempdir(), "coach_core_%d_%d.so" % (os.getuid(), int(os.stat(src).st_mtime)))
    if not os.path.exists(out):
        tmp = "%s.%d" % (out, os.getpid())
        subprocess.check_call(["cc", "-O2", "-shared", "-fPIC", src, "-I" + os.path.join(u, "include"),
                               os.path.join(u, "lib", lib), "-Wl,-rpath," + os.path.join(u, "lib"), "-o", tmp])
        os.replace(tmp, out)
    return ctypes.CDLL(out)

class Symbols:
    def __init__(self, path):
        self.a2n, self.n2a = {}, {}
        for ln in open(path, errors="replace"):
            p = ln.rstrip("\n").split(" ", 2)
            if len(p) == 3:
                a = int(p[0], 16); self.a2n.setdefault(a, p[2]); self.n2a.setdefault(p[2], a)
        self.keys = sorted(self.a2n)
    def __getitem__(self, name): return self.n2a[name] if not isinstance(name, int) else name
    def near(self, a):
        i = bisect.bisect_right(self.keys, a) - 1
        if i < 0: return "0x%08x" % a
        b = self.keys[i]
        return self.a2n[b] if a == b else "%s+0x%x" % (self.a2n[b], a - b) if a - b < 0x10000 else "0x%08x" % a

def rewrite_privileged(img, base=0xc0000000):
    """Turn the ThreadX context/timer instructions into accesses to the private pages.
    Everything that matters is in the resident image; other hits are data."""
    W = lambda op, rt, off: op << 26 | rt << 16 | (off & 0xffff)      # op rt, off($zero)
    LW, SW, VT, SH = 0x23, 0x2b, -0x2000, -0x1000
    stat = collections.Counter()
    for off in range(0, len(img) - 3, 4):
        w = struct.unpack_from("<I", img, off)[0]
        if w >> 26 != 0x10: continue
        rs, rt, rd, low = w >> 21 & 31, w >> 16 & 31, w >> 11 & 31, w & 0x7ff
        new, resident = None, off < 0x92000
        if rs == 0 and rd == 15 and low == 1: new = 0x3c008000 | rt << 16               # EBase: core 0
        elif not resident: continue
        elif rs == 0 and low == 0 and rd in (9, 11, 13): new = W(LW, rt, VT + {9: 0, 11: 4, 13: 8}[rd])
        elif rs == 4 and low == 0 and rd in (9, 11, 13): new = W(SW, rt, VT + {9: 0, 11: 4, 13: 8}[rd])
        elif rs == 10 and low == 0: new = W(LW, rd, SH + 4 * rt)                          # rdpgpr
        elif rs == 14 and low == 0: new = W(SW, rt, SH + 4 * rd)                          # wrpgpr
        elif w == 0x42000020: new = W(SW, 0, VT + 0xc)                                    # wait
        elif w == 0x42000018 and base + off < 0xc008b2fc:                                 # eret out of set 1
            new = 0x08000000 | (STUB_EXIT >> 2 & 0x3ffffff)
        if new is not None: struct.pack_into("<I", img, off, new); stat[(rs, rd if rs != 14 else 99)] += 1
    return sum(stat.values())

STUB_ENTER, STUB_EXIT = 0xffffd000, 0xffffd100

def stubs():
    k0 = 26
    lw = lambda rt, o: 0x8c000000 | rt << 16 | (o & 0xffff)
    enter = [lw(k0, -0x1000 + 0x80), 0x409a7000,             # EPC
             0x401a6000, 0x375a0002, 0x409a6000,             # Status.EXL = 1
             0x3c1ac000, 0x375a0180, 0x03400008, 0]          # j 0xc0000180
    leave = [lw(r, -0x1000 + 4 * r) for r in range(1, 32)] + [0x42000018, 0]
    b = bytearray(0x1000)
    struct.pack_into("<%dI" % len(enter), b, 0, *enter); struct.pack_into("<%dI" % len(leave), b, 0x100, *leave)
    return bytes(b)

class Machine:
    EV = {1: "watchdog reset", 2: "bad address", 3: "uart", 4: "cpu exception", 5: "idle with nothing pending"}
    def __init__(self, image, syms, patches=(), out=sys.stdout):
        self.sym, self.out = Symbols(syms), out
        img = bytearray(open(image, "rb").read())
        for va, data in patches:
            o = va - 0xc0000000; old = bytes(img[o:o + len(data)]); img[o:o + len(data)] = data
            self.log("patch", "%s: %s -> %s" % (self.sym.near(va), old.hex(), data.hex()))
        n = rewrite_privileged(img)
        self.uc = uc = Uc(UC_ARCH_MIPS, UC_MODE_MIPS32 + UC_MODE_LITTLE_ENDIAN)
        uc.ctl_set_cpu_model(UC_CPU_MIPS32_34KF)
        self.core = build_core()
        self.core.core_time.restype = ctypes.c_uint64
        self.core.core_io_get.restype = ctypes.c_uint32
        self.core.core_irq_at.argtypes = [ctypes.c_int, ctypes.c_uint64]
        self._io, self._ev = IO_CB(self._on_io), EV_CB(self._on_ev)
        r = self.core.core_attach(uc._uch, self._io, self._ev)
        assert r == 0, "core_attach failed at step %d" % r
        uc.mem_write(DRAM_PA, bytes(img)); uc.mem_write(STUB_PA, stubs())
        self.io_hooks, self.funcs, self.stop_reason, self.uart = {}, {}, None, [bytearray(), bytearray()]
        self.faults = collections.Counter(); self.err = None
        self.log("load", "image 0x%x bytes, %d privileged instructions rewritten" % (len(img), n))
        uc.reg_write(UC_MIPS_REG_CP0_STATUS, 0x00000000)

    # -- logging ---------------------------------------------------------------------------
    def ms(self): return self.core.core_time() / 200e3
    def log(self, tag, msg):
        t = "%9.3f" % self.ms() if hasattr(self, "core") else " " * 9
        self.out.write("%s [%s] %s\n" % (t, tag, msg)); self.out.flush()

    # -- memory / registers ----------------------------------------------------------------
    @staticmethod
    def pa(va):
        va &= 0xffffffff
        if va >= 0xe0000000: return DRAM_PA + va - 0xe0000000
        if va >= 0xc0000000: return DRAM_PA + va - 0xc0000000
        if va >= 0x80000000:
            p = va & 0x1fffffff
            return DRAM_PA + p if p < 0x10000000 else p
        return DRAM_PA + (va & 0x1fffffff)
    def rd(self, va, n): return bytes(self.uc.mem_read(self.pa(va), n))
    def wr(self, va, b): self.uc.mem_write(self.pa(va), bytes(b))
    def r32(self, va): return struct.unpack("<I", self.rd(va, 4))[0]
    def r16(self, va): return struct.unpack("<H", self.rd(va, 2))[0]
    def r8(self, va): return self.rd(va, 1)[0]
    def w32(self, va, v): self.wr(va, struct.pack("<I", v & 0xffffffff))
    def cstr(self, va, n=400):
        if not va: return "(null)"
        out = b""
        while len(out) < n:
            c = self.rd(va + len(out), min(64, 0x1000 - (va + len(out)) % 0x1000)); i = c.find(b"\0")
            if i >= 0: return (out + c[:i]).decode("latin1")
            out += c
        return out.decode("latin1")
    def reg(self, n): return self.uc.reg_read(REG[n])
    def setreg(self, n, v): self.uc.reg_write(REG[n], v & 0xffffffff)
    def arg(self, i): return self.reg("A%d" % i) if i < 4 else self.r32(self.reg("SP") + 4 * i)

    # -- device model API ------------------------------------------------------------------
    def io_hook(self, pa, fn): self.io_hooks[pa] = fn; self.core.core_io_hook(pa, 1)
    def io_set(self, pa, v): self.core.core_io_set(pa, v & 0xffffffff)
    def io_get(self, pa): return self.core.core_io_get(pa)
    def irq(self, n, delay=0): self.core.core_irq_at(n, int(delay)) if delay else self.core.core_irq(n)
    def on(self, name, fn):
        """Call fn(machine) whenever the function `name` (symbol or address) is entered. If fn
        returns an int, the function is replaced: v0 = that value and control returns to ra."""
        a = self.sym[name]
        def cb(uc, addr, size, _):
            try: r = fn(self)
            except Exception as e: self.err = e; uc.emu_stop(); return
            if r is not None and r is not NotImplemented:
                self.setreg("V0", int(r)); self.setreg("PC", self.reg("RA"))
        self.uc.hook_add(UC_HOOK_CODE, cb, begin=a, end=a)
    def _on_io(self, pa, wr, val, pc, _):
        try:
            r = self.io_hooks[pa](self, wr, val, pc)
            if r is not None and not wr: self.io_set(pa, r)
        except Exception as e: self.err = e; self.uc.emu_stop()
    def _on_ev(self, kind, a, b):
        if kind == 3:
            u = self.uart[a]; u.append(b)
            if b == 10 or len(u) > 300: self.log("UART%d" % a, u.decode("latin1").rstrip("\r\n")); u.clear()
        elif kind == 2:
            self.faults[(a, b)] += 1
            if self.faults[(a, b)] <= 3: self.log("FAULT", "bad address 0x%08x at %s ra=%s" % (a, self.sym.near(b), self.sym.near(self.reg("RA"))))
        elif kind == 4: self.log("EXC", "cpu exception %d at %s" % (a, self.sym.near(b)))
        else: self.stop_reason = self.EV[kind]; self.log("EVENT", self.EV[kind] + " at " + self.sym.near(a or self.reg("PC")))

    # -- printf ----------------------------------------------------------------------------
    def printf(self, fmt, first):
        n = [first]
        def nxt(): v = self.arg(n[0]); n[0] += 1; return v
        def sub(m):
            f, c = m.group(0), m.group(0)[-1]
            if c == "%": return "%"
            f = re.sub(r"[hlLqjzt]+(?=.$)", "", f)
            if "*" in f: f = f.replace("*", str(nxt()), 1)
            if re.search(r"ll.$", m.group(0)):
                n[0] += n[0] & 1; lo, hi = nxt(), nxt(); v = lo | hi << 32
            else: v = nxt()
            if c == "s": return f % self.cstr(v)
            if c == "p": return "0x%08x" % v
            if c == "c": return chr(v & 0xff)
            if c in "di": v = v - (1 << 32) if v >> 31 and v < 1 << 32 else v
            if c in "feEgG": n[0] += 1; return "<float>"
            return f.replace("u", "d").replace("i", "d") % v
        try: return re.sub(r"%[-+ #0]*[\d*]*(?:\.[\d*]+)?[hlLqjzt]*[a-zA-Z%]", sub, fmt)
        except Exception: return fmt

    # -- run -------------------------------------------------------------------------------
    def run(self, seconds, entry=0xc0000600):
        try: self.uc.emu_start(entry, 0, timeout=int(seconds * 1e6))
        except UcError as e: self.stop_reason = "unicorn: %s" % e
        if self.err: raise self.err
        return self.stop_reason or "time limit"
    def recent(self, n=40):
        b = (ctypes.c_uint32 * 256)(); self.core.core_recent(b); out = []
        for a in list(b)[-n:]:
            s = self.sym.near(a)
            if not out or out[-1] != s: out.append(s)
        return out
    def stats(self):
        b = (ctypes.c_uint64 * 6)(); self.core.core_stats(b)
        return dict(zip(("time", "irqs", "exceptions", "ticks", "wdt_on", "wdt_at"), b))
