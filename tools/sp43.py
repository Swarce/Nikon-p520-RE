#!/usr/bin/env python3
"""Build and read back the P520 boot-time card probe.

The main app runs a debug script off the SD card on every media mount: the function
DcuValidateBufferIntegrity (c0027810), called unconditionally from _fx_media_open_ex
(c01cd7dc), looks for  \\DCIM\\100COACH\\$$SP43$_$.txt  on the card being mounted, runs its
commands, and writes the output to  \\DCIM\\100COACH\\CMD_OUTPUT.LOG  on the same card.

Command grammar (from the disassembly):
    RL <delay> <hexaddr>    read one 32-bit word; delay 0 = read now, else in a thread
    WL <addr> <value> ...   WRITE a word   (NOT USED HERE - would change hardware)
    FC <addr> <n> <args...>  CALL a function (NOT USED HERE)
    ROSC / TIMING            ring-oscillator / timing measurements
`gen` emits an RL-only script: it only reads memory, so it is safe on any camera. `decode`
parses the CMD_OUTPUT.LOG the camera writes back and annotates the known addresses.
"""
import sys, struct

# Safe reads: DRAM words that are constants of the loaded firmware (prove the app reached the
# card mount and DRAM holds the image), plus two scratchpad words the firmware itself reads
# routinely (the boot-source/CFG strap and the ROM's boot-header copy). None has a read side
# effect; none is a peripheral FIFO/clear register.
PROBE = [
    ("c0000604", 0x3C0B7E00, "DRAM: _start constant - nonzero means the app reached card mount"),
    ("c0000600", 0x400A8000, "DRAM: _start constant"),
    ("c0000180", 0x401A6800, "DRAM: exception vector word 0"),
    ("bfc37dfc", None,       "boot-source / CFG word (strap). bit12=USB, bit13=SD, bits7:2=source"),
    ("bfc37e00", None,       "ROM boot-header copy, first word"),
]

def gen(path):
    with open(path, "wb") as f:
        for addr, _, _ in PROBE:
            f.write(("RL 0 %s\r\n" % addr).encode())
    print("wrote %s (%d read commands, read-only)" % (path, len(PROBE)))
    print("place it on the card as   DCIM\\100COACH\\$$SP43$_$.txt")
    print("after boot, read back      DCIM\\100COACH\\CMD_OUTPUT.LOG   with:  sp43.py decode CMD_OUTPUT.LOG")

def decode_cfg(v):
    if v & 0x1000: src = "USB (0x1c)"
    elif v & 0x2000: src = "SD (code 1)"
    else:
        c = (v >> 2) & 0x3f
        src = {1:"SD",3:"UART",4:"MMC",6:"MS PRO",0x1c:"USB",0x1d:"SSFDC",0x21:"SD/SFCU",0x23:"SD_ALT"}.get(c, "code 0x%x" % c)
    return "boot source = %s" % src

def decode(path):
    exp = {a.lower(): (v, d) for a, v, d in PROBE}
    got = {}
    for ln in open(path, errors="replace"):
        # lines look like:  RL: 0xC0000604 = 0x3C0B7E00
        s = ln.strip()
        if s.startswith("RL:") and "=" in s:
            try:
                a = int(s.split("0x")[1].split()[0], 16); v = int(s.rsplit("0x", 1)[1], 16)
            except (IndexError, ValueError): continue
            got["%08x" % a] = v
            print("  0x%08X = 0x%08X   %s" % (a, v, exp.get("%08x" % a, (0, ""))[1]))
            if a == 0xbfc37dfc: print("     -> " + decode_cfg(v))
    if not got:
        print("  no RL output found. If the camera never wrote CMD_OUTPUT.LOG at all, it halted")
        print("  before it mounted the card (consistent with an early load/decompress failure).")

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "gen": gen(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "decode": decode(sys.argv[2])
    else: print(__doc__); print("usage: sp43.py gen OUT  |  sp43.py decode CMD_OUTPUT.LOG")
