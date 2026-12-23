"""Peripheral models. Each one states where its behaviour was read from."""

class Clocks:
    """CGU unit gating. The driver's own table (s_cguUnitEnData, 73 entries of 0x1c bytes) names
    each unit's enable register and its bit in one of three status words that VerifyUnits compares."""
    STATUS = (0x1000800c, 0x10008010, 0x10008014)
    def __init__(self, m):
        t = m.sym["CCguUnitMgmtImpl::s_cguUnitEnData"]; self.on = {}
        for i in range(0x49):
            name, mask, _, grp, _, reg, _ = [m.r32(t + i * 0x1c + 4 * k) for k in range(7)]
            if not reg: continue
            m.io_hook(reg & 0x1fffffff, self.write(m.cstr(name), mask, self.STATUS[grp]))
    def write(self, name, mask, st):
        def f(m, wr, val, pc):
            if wr: m.io_set(st, m.io_get(st) & ~mask | (mask if val & 1 else 0)); self.on[name] = val & 1
        return f

class Dram:
    """DcuGetDramAttributes: geometry index, 7 = 512 MB, which is what _start maps."""
    def __init__(self, m): m.io_set(0x18003c10, 7)

def attach_all(m, **opt):
    m.dev = {c.__name__: c(m) for c in (Clocks, Dram)}
