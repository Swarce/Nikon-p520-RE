/* COACH SoC core for coachemu.py: the hot paths that are too slow in Python.
 *
 *   - address translation (what the firmware's own TLB entries set up)
 *   - virtual time (CP0 Count/Compare) driven by executed instructions, with idle skipping
 *   - interrupt controller 0xb0800200 (15 banks, banks 5..14 cascade into bank 3)
 *   - exception entry/exit with shadow register sets (Unicorn does not switch sets)
 *   - watchdog, UART 0/1, everything else as a flat register file
 *
 * Works on the uc_engine that Python created. Privileged instructions in the image are
 * rewritten by coachemu.py into loads/stores on two private pages at the top of the address
 * space (reachable from $zero): VT_PAGE (virtual CP0) and SH_PAGE (shadow register set 0).
 */
#include <unicorn/unicorn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define DRAM_PA   0x40000000u          /* where DRAM lives in Unicorn's address space */
#define DRAM_SZ   0x20000000u
#define IO_PA     0x10000000u
#define IO_SZ     0x0fc00000u
#define AUX_PA    0x2fffd000u          /* 0xffffd000 stubs, 0xffffe000 VT_PAGE, 0xffffffff.. SH_PAGE */
#define BAD_PA    0x2fff0000u          /* dummy page behind addresses with no mapping */
#define STUB_VA   0xffffd000u

#define VT_COUNT 0x00
#define VT_COMPARE 0x04
#define VT_CAUSE 0x08
#define VT_WAIT  0x0c

typedef void (*io_cb)(uint32_t pa, int is_write, uint32_t value, uint32_t pc, void *user);
typedef void (*ev_cb)(int kind, uint32_t a, uint32_t b);

enum { EV_WDT_RESET = 1, EV_FAULT, EV_UART_TX, EV_EXCEPTION, EV_IDLE_DEAD };

static uc_engine *uc;
static uint32_t *io;                    /* flat register file */
static uint8_t  *io_seen;               /* per register: bit0 read, bit1 written, bit2 python hook */
static uint64_t vt, next_check, count_base;
static uint32_t compare; static int tmr_pending, tmr_armed; static uint64_t tmr_at;
static uint32_t isr_[16], ier_[16];
static int      wdt_on; static uint64_t wdt_at; static int wdt_stage; static uint32_t wdt_per1, wdt_per2;
static int      wdt_enforce = 1;
static uint32_t cause_exc;              /* ExcCode of the exception being delivered, <<2 */
static uint8_t  rxq[2][4096]; static unsigned rxh[2], rxt[2];
static io_cb    pyio; static ev_cb pyev;
static uint32_t bad_va, bad_pc; static int bad_pending, bad_kind;
static uint64_t n_irq, n_exc, n_tick;
static uint32_t last_pc[256]; static unsigned last_i;
static uint32_t cycles_per_insn = 1;

typedef struct { uint64_t at; int irq; int used; } dev_ev;
static dev_ev evq[256];

static uint32_t pc_(void){ uint32_t p; uc_reg_read(uc, UC_MIPS_REG_PC, &p); return p; }
static uint32_t count_(void){ return (uint32_t)(vt + count_base); }

/* ---- time and interrupts ---- */
static void irq_raise(int irq){ isr_[irq >> 5] |= 1u << (irq & 31); next_check = 0; }

static uint32_t ip_bits(void){
    uint32_t ip = 0;
    for (int b = 14; b >= 5; b--)
        if (isr_[b] & ier_[b]) isr_[3] |= 1u << (22 + b - 5);
    for (int b = 0; b < 5; b++)
        if (isr_[b] & ier_[b]) ip |= 1u << (10 + b);
    if (tmr_pending) ip |= 0x8000;
    return ip;
}

static uint64_t next_event(void){
    uint64_t n = ~0ull;
    if (tmr_armed && tmr_at < n) n = tmr_at;
    if (wdt_on && wdt_at < n) n = wdt_at;
    for (int i = 0; i < 256; i++) if (evq[i].used && evq[i].at < n) n = evq[i].at;
    return n;
}

static void run_events(void){
    if (tmr_armed && vt >= tmr_at){ tmr_armed = 0; tmr_pending = 1; n_tick++; }
    for (int i = 0; i < 256; i++) if (evq[i].used && vt >= evq[i].at){ evq[i].used = 0; irq_raise(evq[i].irq); }
    if (wdt_on && vt >= wdt_at){
        if (!wdt_stage){ wdt_stage = 1; wdt_at = vt + (wdt_per2 ? wdt_per2 : 1000000); irq_raise(0x4e); }
        else { wdt_on = 0; if (pyev) pyev(EV_WDT_RESET, pc_(), 0); if (wdt_enforce) uc_emu_stop(uc); }
    }
}

static const int GPR[32] = { UC_MIPS_REG_0,UC_MIPS_REG_1,UC_MIPS_REG_2,UC_MIPS_REG_3,UC_MIPS_REG_4,UC_MIPS_REG_5,
  UC_MIPS_REG_6,UC_MIPS_REG_7,UC_MIPS_REG_8,UC_MIPS_REG_9,UC_MIPS_REG_10,UC_MIPS_REG_11,UC_MIPS_REG_12,UC_MIPS_REG_13,
  UC_MIPS_REG_14,UC_MIPS_REG_15,UC_MIPS_REG_16,UC_MIPS_REG_17,UC_MIPS_REG_18,UC_MIPS_REG_19,UC_MIPS_REG_20,
  UC_MIPS_REG_21,UC_MIPS_REG_22,UC_MIPS_REG_23,UC_MIPS_REG_24,UC_MIPS_REG_25,UC_MIPS_REG_26,UC_MIPS_REG_27,
  UC_MIPS_REG_28,UC_MIPS_REG_29,UC_MIPS_REG_30,UC_MIPS_REG_31 };

/* Enter the firmware's general exception vector the way the silicon does: remember EPC, set
 * EXL, switch to shadow set 1. The stub at STUB_VA does the CP0 part in guest code. */
static void enter_exception(uint32_t epc, int code){
    uint32_t sh[36]; void *pv[32];
    for (int i = 0; i < 32; i++) pv[i] = &sh[i];
    uc_reg_read_batch(uc, (int *)GPR, pv, 32);
    sh[0] = 0; sh[32] = epc;
    uc_mem_write(uc, AUX_PA + 0x2000, sh, 33 * 4);
    cause_exc = (uint32_t)code << 2;
    if (code) n_exc++; else n_irq++;
    uint32_t v = STUB_VA; uc_reg_write(uc, UC_MIPS_REG_PC, &v);
}

static void h_block(uc_engine *u, uint64_t addr, uint32_t size, void *d){
    vt += (size >> 2) * cycles_per_insn;
    last_pc[last_i++ & 255] = (uint32_t)addr;
    if (vt < next_check && !bad_pending) return;
    if ((uint32_t)addr >= STUB_VA) return;
    if (bad_pending){
        bad_pending = 0;
        if (pyev) pyev(EV_FAULT, bad_va, bad_pc);
        enter_exception(bad_pc, bad_kind);
        return;
    }
    run_events();
    uint32_t ip = ip_bits();
    if (ip){
        uint32_t st; uc_reg_read(uc, UC_MIPS_REG_CP0_STATUS, &st);
        if ((st & 7) == 1 && (st & ip & 0xff00)){ enter_exception((uint32_t)addr, 0); next_check = vt + 1; return; }
        next_check = vt + 64;           /* masked: look again shortly */
        return;
    }
    next_check = next_event();
}

/* CPU-raised exceptions (syscall, break, trap, address error, reserved instruction ...) */
static void h_intr(uc_engine *u, uint32_t no, void *d){
    /* QEMU EXCP_* -> architectural ExcCode */
    static const struct { int q, a; } map[] = { {11,4},{12,5},{13,6},{14,8},{15,9},{16,10},{17,11},{18,12},{19,13},{20,15} };
    int code = 0; uint32_t pc = pc_();
    if (pyev) pyev(EV_EXCEPTION, no, pc);
    for (unsigned i = 0; i < sizeof map / sizeof *map; i++) if (map[i].q == (int)no) code = map[i].a;
    enter_exception(pc, code ? code : 10);
}

/* ---- address translation ---- */
static bool h_tlb(uc_engine *u, uint64_t va64, uc_mem_type type, uc_tlb_entry *e, void *d){
    uint32_t va = (uint32_t)va64, pa;
    if (va >= 0xffffd000u)       pa = AUX_PA + (va - 0xffffd000u);
    else if (va >= 0xe0000000u)  pa = DRAM_PA + (va - 0xe0000000u);
    else if (va >= 0xc0000000u)  pa = DRAM_PA + (va - 0xc0000000u);
    else if (va >= 0x80000000u){ uint32_t p = va & 0x1fffffffu; pa = p < 0x10000000u ? DRAM_PA + p : p; }
    else if (va < 0x20000000u)   pa = DRAM_PA + va;     /* tlb_map_zero: NULL page is backed */
    else {
        if (!bad_pending){ bad_pending = 1; bad_va = va; bad_pc = pc_(); bad_kind = type == UC_MEM_WRITE ? 3 : 2; }
        next_check = 0; pa = BAD_PA;
    }
    e->paddr = pa & ~0xfffu; e->perms = UC_PROT_ALL; return true;
}

/* ---- registers ---- */
static uint64_t io_read(uc_engine *u, uint64_t off, unsigned size, void *d){
    uint32_t pa = IO_PA + (uint32_t)off, r = pa & ~3u, v; unsigned i = (r - IO_PA) >> 2;
    if (io_seen[i] & 4){ pyio(r, 0, 0, pc_(), NULL); }
    v = io[i];
    if ((r & ~0x1ffu) == 0x10800200u && r < 0x108003e0u){
        int b = (r - 0x10800200u) >> 5;
        switch (r & 0x1f){ case 0x08: v = ier_[b]; break; case 0x0c: v = isr_[b]; break;
                           case 0x10: ip_bits(); v = isr_[b] & ier_[b]; break; }
    } else if ((r & ~0x20ffu) == 0x10010100u){           /* UART 0 (0x100101xx) / 1 (0x100121xx) */
        int p = (r >> 13) & 1;
        if ((r & 0xff) == 0x70){ unsigned n = rxh[p] - rxt[p]; if (n > 8) n = 8; v = 0x10 | ((8 - n) << 8); }
        else if ((r & 0xff) == 0x6c) v = rxh[p] != rxt[p] ? rxq[p][rxt[p]++ & 4095] : 0;
    }
    io_seen[i] |= 1;
    return size == 4 ? v : (v >> ((pa & 3) * 8)) & ((1u << (size * 8)) - 1);
}

static void io_write(uc_engine *u, uint64_t off, unsigned size, uint64_t val, void *d){
    uint32_t pa = IO_PA + (uint32_t)off, r = pa & ~3u, v = (uint32_t)val; unsigned i = (r - IO_PA) >> 2;
    if (size != 4){ unsigned sh = (pa & 3) * 8; uint32_t m = ((1u << (size * 8)) - 1) << sh; v = (io[i] & ~m) | ((v << sh) & m); }
    io[i] = v; io_seen[i] |= 2;
    if ((r & ~0x1ffu) == 0x10800200u && r < 0x108003e0u){
        int b = (r - 0x10800200u) >> 5;
        switch (r & 0x1f){ case 0x00: isr_[b] |= v; break; case 0x04: isr_[b] &= ~v; break; case 0x08: ier_[b] = v; break; }
        next_check = 0;
    } else if ((r & ~0x20ffu) == 0x10010100u){
        if ((r & 0xff) == 0x6c && pyev) pyev(EV_UART_TX, (r >> 13) & 1, v & 0xff);
    } else if (r == 0x10801040u){                        /* watchdog: 1 = (re)start, 0 = stop */
        wdt_on = v & 1; wdt_stage = 0; wdt_at = vt + (wdt_per1 ? wdt_per1 : 100000000); next_check = 0;
    } else if (r == 0x1080104cu) wdt_per1 = v;
    else if (r == 0x10801050u) wdt_per2 = v;
    if (io_seen[i] & 4) pyio(r, 1, v, pc_(), NULL);
}

static void arm_timer(void){ tmr_at = vt + (uint32_t)(compare - count_()); if (tmr_at == vt) tmr_at = vt + (1ull << 32); tmr_armed = 1; }

static uint64_t vt_read(uc_engine *u, uint64_t off, unsigned size, void *d){
    switch (off & 0xfff){
    case VT_COUNT: vt += 2; return count_();
    case VT_COMPARE: return compare;
    case VT_CAUSE: return ip_bits() | cause_exc;
    } return 0;
}
static void vt_write(uc_engine *u, uint64_t off, unsigned size, uint64_t v, void *d){
    switch (off & 0xfff){
    case VT_COUNT: count_base = (uint32_t)v - vt; arm_timer(); break;
    case VT_COMPARE: compare = (uint32_t)v; tmr_pending = 0; arm_timer(); break;
    case VT_CAUSE: break;
    case VT_WAIT: {                                      /* `wait`: skip to the next event */
        uint64_t n = next_event();
        if (n == ~0ull){ if (pyev) pyev(EV_IDLE_DEAD, 0, 0); uc_emu_stop(uc); }
        else if (n > vt) vt = n;
        break; }
    } next_check = 0;
}

/* ---- API for Python ---- */
int core_attach(uc_engine *engine, io_cb iocb, ev_cb evcb){
    uc_hook h; uc = engine; pyio = iocb; pyev = evcb;
    io = calloc(IO_SZ, 1); io_seen = calloc(IO_SZ / 4, 1);
    if (uc_ctl_tlb_mode(uc, UC_TLB_VIRTUAL)) return 1;
    if (uc_mem_map(uc, DRAM_PA, DRAM_SZ, UC_PROT_ALL)) return 2;
    if (uc_mem_map(uc, 0x1fc00000, 0x00100000, UC_PROT_ALL)) return 3;       /* boot ROM + scratchpad */
    if (uc_mem_map(uc, AUX_PA, 0x1000, UC_PROT_ALL)) return 4;
    if (uc_mmio_map(uc, AUX_PA + 0x1000, 0x1000, vt_read, NULL, vt_write, NULL)) return 5;
    if (uc_mem_map(uc, AUX_PA + 0x2000, 0x1000, UC_PROT_ALL)) return 6;
    if (uc_mem_map(uc, BAD_PA, 0x1000, UC_PROT_ALL)) return 7;
    if (uc_mmio_map(uc, IO_PA, IO_SZ, io_read, NULL, io_write, NULL)) return 8;
    if (uc_hook_add(uc, &h, UC_HOOK_TLB_FILL, h_tlb, NULL, 1, 0)) return 9;
    if (uc_hook_add(uc, &h, UC_HOOK_BLOCK, h_block, NULL, 1, 0)) return 10;
    if (uc_hook_add(uc, &h, UC_HOOK_INTR, h_intr, NULL, 1, 0)) return 11;
    return 0;
}
void     core_io_set(uint32_t pa, uint32_t v){ io[(pa - IO_PA) >> 2] = v; }
uint32_t core_io_get(uint32_t pa){ return io[(pa - IO_PA) >> 2]; }
void     core_io_hook(uint32_t pa, int on){ if (on) io_seen[(pa - IO_PA) >> 2] |= 4; else io_seen[(pa - IO_PA) >> 2] &= ~4; }
int      core_io_seen(uint32_t pa){ return io_seen[(pa - IO_PA) >> 2]; }
void     core_irq(int irq){ irq_raise(irq); }
int      core_irq_at(int irq, uint64_t delay){
    for (int i = 0; i < 256; i++)
        if (!evq[i].used){ evq[i] = (dev_ev){ vt + delay, irq, 1 }; next_check = 0; return 0; }
    return -1;
}
void     core_uart_rx(int port, const uint8_t *b, unsigned n){ while (n--) rxq[port][rxh[port]++ & 4095] = *b++; irq_raise(port ? 0x98 : 0x99); }
uint64_t core_time(void){ return vt; }
void     core_wdt_enforce(int on){ wdt_enforce = on; }
void     core_speed(uint32_t c){ cycles_per_insn = c; }
void     core_stats(uint64_t *o){ o[0] = vt; o[1] = n_irq; o[2] = n_exc; o[3] = n_tick; o[4] = wdt_on; o[5] = wdt_at; }
void     core_recent(uint32_t *o){ for (int i = 0; i < 256; i++) o[i] = last_pc[(last_i + i) & 255]; }
