# Boot-time SD probe (`$$SP43$_$.txt`) — read-only "did the camera reach the card?" test

## What it is
The P520 main app runs a debug command file off the SD card on **every media mount**:
`DcuValidateBufferIntegrity` (`c0027810`), called unconditionally from `_fx_media_open_ex`
(`c01cd7dc`), looks for `\DCIM\100COACH\$$SP43$_$.txt` on the card, executes its lines, and
writes results to `\DCIM\100COACH\CMD_OUTPUT.LOG` on the same card. This is in the retail v1.1
image; no debug build or UART is needed.

Commands: `RL <delay> <hexaddr>` reads a 32-bit word (delay 0 = immediately); `WL`/`FC` **write
a register / call a function**; `ROSC`/`TIMING` measure clocks. `tools/sp43.py` emits an
**RL-only** file — it only reads memory, so it cannot change anything on the camera.

## Why run it
It answers one question without opening the camera: **does the bricked camera get far enough
to mount the SD card?**
- **A `CMD_OUTPUT.LOG` appears** → the app reached the card mount and runs commands from the
  card. That would be a no-solder foothold (and, with `WL`/`FC`, a possible recovery channel —
  not attempted here).
- **No log appears** → the camera halts *before* it mounts the card. That is the expected
  result and fits the leading theory (an early load/decompress failure, before the UI section).

## Procedure (read-only, low risk)
1. Format a spare SD card FAT (nothing valuable on it). An ordinary 2–32 GB card is fine.
2. Create the folder `DCIM\100COACH\` and put `$$SP43$_$.txt` (from `tools/sp43.py gen`) in it.
3. Insert, power the camera on, give it ~30 s, power off, pull the card.
4. Look for `DCIM\100COACH\CMD_OUTPUT.LOG`. Decode it: `python3 tools/sp43.py decode CMD_OUTPUT.LOG`.
   On a working camera the first read returns `0x3C0B7E00`; the `bfc37dfc` line reveals the
   boot-source/strap (CFG) value.

## Safety
- The provided file is **RL only** → pure reads, no hardware writes, no code calls. Safe on the
  bricked camera and on a working one.
- The script runs on any camera whenever this card is mounted, so **delete the file (or reformat)
  before using the card normally**.
- **Never** put `WL` or `FC` lines on a card you will use in a camera you care about — those
  write registers / call code and can brick or misconfigure it. `tools/sp43.py` never emits them.
