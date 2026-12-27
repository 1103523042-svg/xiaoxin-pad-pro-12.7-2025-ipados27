#!/usr/bin/env python3
"""Patch a COPY of an MH_FILESET XNU kernel with diag10 probes:
  - Stage 1 (blue band 1):      _start (MMU off)
  - Stage 2 (magenta band 2):   pre-MMU before msr SCTLR_EL1, x0 (primary CPU x21==0 only!)
      + Cave B2: fills vinfo and maps 24 MiB (12 x 2 MiB NC blocks) of the
        framebuffer into TTBR1 L2[0..11] using T1SZ=26 (38-bit VA) L1 index.
  - _assert_ml_cpu_signal_is_enabled+0x2c: nop (0x14000003 -> 0xd503201f)
      Relaxes DEVELOPMENT-only pre-IRQ SIGPdisabled==0x80000000 check that races
      with _sheng_sigp_recover() clearing SIGPdisabled asynchronously on SMP cores.
      The expected_enabled==TRUE branch remains fully enforced.
  - _native_source_root_policies_load bl _vr_open -> bl _vr_open_header:
      Authenticates the signed 544-byte header policies (full SHA-256 hash tables
      are verified from UFS by Tb375fcIpadosRoot.h).
  - _vc_colors[0..7][2]: OR 0xFF000000 (alpha 0x00 -> 0xFF)
      MT6897 OVL0/OVL1 leaves per-pixel alpha blending enabled (AEN=1), so
      alpha=0x00 text pixels rendered invisible black-on-black. Fixing the
      32-bit palette makes -v -uketextconsole draw opaque white on opaque black.
  - OSMetaClass::preModLoad / postModLoad lock-order cave (Run 1 +0x0980..+0x0B70):
      Acquires __ZL9sKextLock before _sStalledClassesLock in preModLoad and
      releases it after _sStalledClassesLock in postModLoad, preventing the
      sKextLock <-> sStalledClassesLock AB-BA deadlock with IOConfigThread
      (permanent source fix also ported to build_v20at_boe_kernel.py).
  - Data APFS volume UUID cstring fix (405CF527-... -> 77CF13A5-...):
      Replaces the stale owner-data-volume.h UUID embedded in __TEXT.__cstring
      with the real 64 GiB persistent Data volume UUID inside data.dbr.
  - Shared post-MMU right-edge band painter (rightmost 128 px = 512 B/row, clobbers only x9..x15):
    - Band 3  (yellow):   AFTER_MMU_VA (re-executes mov x0, #0x300000; primary CPU x21==0 only!)
    - Post-console milestones (_kernel_bootstrap_thread & _bsd_init):
      - Band 4  (cyan):     _kernel_bootstrap_thread before bl _PE_init_iokit
      - Band 5  (white):    _kernel_bootstrap_thread after  bl _PE_init_iokit
      - Band 6  (orange):   _kernel_bootstrap_thread after  bl _initialize_screen
      - Band 7  (red):      _kernel_bootstrap_thread before bl _bsd_init
      - Band 8  (lime):     _bsd_init after  bl _native_source_storage_start
      - Band 9  (purple):   _bsd_init after  bl _IOKitBSDInit
      - Band 10 (sky blue): _bsd_init after  bl _native_legacy_display_late_probe
      - Band 11 (pink):     _bsd_init after  bl _tb375fc_wifi_probe
      - Band 12 (gold):     _bsd_init after  bl _vfs_mountroot
      - Band 13 (mint):     _bsd_init before bl _load_init_program
  - Early exception screen dumper (Run 1 +0x0720..+0x0B70):
      Hooks _ExceptionVectorsBase EL1 SP0/SP1 Sync and SError vectors.
      When TPIDR_EL1 != 0, transparently passes through to the original handler.
      When TPIDR_EL1 == 0, switches to _excepstack_top - 0x400 (SPSel=1) and
      dumps vec/elr/esr/far/spsr/lr/sp0/sp1/x0/x1/sctlr/tcr/fp via panic_screen_main.
  - Early panic screen (xnu-panic-screen.c in Run 2, external gFont in Run 1)

Reuses upstream UniXNU/scripts/xnu-panic-screen.c and Mu-Silicium
FrameBufferSerialPortLib/Font.h without modifying upstream UniXNU.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

# Run 1: +0x0010 .. +0x0B70
STAGE1_REL = 0x0010
STAGE1_LIMIT = 0x0050
STAGE2_REL = 0x0060
STAGE2_LIMIT = 0x0100
POSTMMU_REL = 0x0160
POSTMMU_LIMIT = 0x02C0
FONT_REL = 0x0420
FONT_LIMIT = 0x0300
EARLY_EXC_REL = 0x0720
EARLY_EXC_LIMIT = 0x0260
MODLOAD_REL = 0x0980
MODLOAD_LIMIT = 0x01F0
RUN1_END_REL = 0x0B70

# Unused all-zero 4-byte writable slot at tail of com.apple.kernel __DATA.__common
# (well past _pthread_list_mlock @ 0xfffffff00b9bd060, before __PRELINK_DATA @ 0xfffffff00b9c0000).
MODLOAD_FLAG_VA = 0xFFFFFFF00B9BFF00

STALE_DATA_UUID = b"405CF527-95E8-46AA-9533-0E8082358682"
DEFAULT_DATA_UUID = "77CF13A5-8F25-462A-B2A3-B5A95F2B01C5"

# Run 2: +0x1300 .. +0x1B70
PANIC_REL = 0x1300
PANIC_END_REL = 0x1B70

# BGRA words (little-endian: byte0=B, byte1=G, byte2=R, byte3=A)
# lo = (G << 8) | B, hi = (0xFF << 8) | R
COLORS = {
    1: (0x00FF, 0xFF00),  # blue      #0000FF
    2: (0x00FF, 0xFFFF),  # magenta   #FF00FF
    3: (0xFF00, 0xFFFF),  # yellow    #FFFF00
    4: (0xFFFF, 0xFF00),  # cyan      #00FFFF
    5: (0xFFFF, 0xFFFF),  # white     #FFFFFF
    6: (0x8000, 0xFFFF),  # orange    #FF8000
    7: (0x0000, 0xFFFF),  # red       #FF0000
    8: (0xFF80, 0xFF00),  # lime      #00FF80
    9: (0x00FF, 0xFF80),  # purple    #8000FF
    10: (0x80FF, 0xFF00),  # sky blue #0080FF
    11: (0x80C0, 0xFFFF),  # pink     #FF80C0 (BGRA 0xFFFF80C0)
    12: (0xC000, 0xFFFF),  # gold     #FFC000
    13: (0xFF80, 0xFF80),  # mint     #80FF80
}

PAINT_PREMMU = """
  ldr x1, [{args}, #0x28]
  ldr x2, [{args}, #0x38]
  ldr x3, [{args}, #0x48]
  mul x2, x2, x3
  lsr x2, x2, #4
  bic x2, x2, #7
  mov x4, #{band}
  mul x5, x2, x4
  add x1, x1, x5
  movz w6, #{lo}
  movk w6, #{hi}, lsl #16
1:
  stp w6, w6, [x1], #8
  subs x2, x2, #8
  b.hi 1b
  dsb sy
"""

# Cave B2 runs pre-MMU right before `msr SCTLR_EL1, x0`.
# Live regs that MUST be preserved: x0, x20, x21, x22, x23, x25, x30.
# Scratch regs used: x1..x7, x9.
FB_SETUP = """
  movz x2, #{a3}, lsl #48
  movk x2, #{a2}, lsl #32
  movk x2, #{a1}, lsl #16
  movk x2, #{a0}
  sub x2, x2, x22
  add x2, x2, x23
  ldr w3, [x20, #0x48]
  str w3, [x2, #0]
  ldr w3, [x20, #0x40]
  str w3, [x2, #4]
  ldr w3, [x20, #0x50]
  and w3, w3, #0xff
  str w3, [x2, #8]
  ldr w3, [x20, #0x38]
  str w3, [x2, #0xc]
  ldr x3, [x20, #0x28]
  ldr x7, [x25, #{k1off}]
  tbz x7, #0, 10f
  and x7, x7, #0xfffffffff000
  bic x5, x3, #0x1fffff
  movz x6, #0x0605
  movk x6, #0x0060, lsl #48
  orr x6, x6, x5
  movz x1, #0x20, lsl #16
  mov x9, #12
11:
  str x6, [x7], #8
  add x6, x6, x1
  subs x9, x9, #1
  b.ne 11b
  and x4, x3, #0x1fffff
  movk x4, #{s2}, lsl #32
  movk x4, #{s3}, lsl #48
  str x4, [x2, #0x10]
10:
  dsb sy
  msr SCTLR_EL1, x0
  b target
"""

SEGMENTS: list[tuple[int, int, int, int]] = []


def tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise SystemExit(f"Required tool not found on PATH: {name}")
    return found


def load_segments(data: bytes) -> None:
    magic, _, _, _, ncmds = struct.unpack_from("<IiiII", data, 0)
    if magic != 0xFEEDFACF:
        raise SystemExit("Not a 64-bit Mach-O")
    offset = 32
    SEGMENTS.clear()
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, offset)
        if cmd == 0x19:
            _, vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<16sQQQQ", data, offset + 8)
            if filesize:
                SEGMENTS.append((vmaddr, vmsize, fileoff, filesize))
        offset += size


def file_offset(va: int) -> int:
    for vmaddr, vmsize, fileoff, filesize in SEGMENTS:
        if vmaddr <= va < vmaddr + min(vmsize, filesize):
            return fileoff + (va - vmaddr)
    raise SystemExit(f"{va:#x} is not in a file-backed segment of this kernel")


def unixthread_pc(data: bytes) -> int:
    offset = 32
    for _ in range(struct.unpack_from("<I", data, 16)[0]):
        cmd, size = struct.unpack_from("<II", data, offset)
        if cmd == 0x5:
            return struct.unpack_from("<Q", data, offset + 16 + 32 * 8)[0]
        offset += size
    raise SystemExit("No LC_UNIXTHREAD in kernel")


def kernel_symbols(kernel: Path) -> tuple[dict[int, str], dict[str, int]]:
    """Return (addr -> name, name -> addr) for com.apple.kernel symbols only (handles MH_FILESET)."""
    out = subprocess.run([tool("llvm-nm"), "-n", str(kernel)], capture_output=True, text=True, check=True).stdout
    by_addr: dict[int, str] = {}
    by_name: dict[str, int] = {}
    for line in out.splitlines():
        if line.startswith("Symbols for ") and not line.startswith("Symbols for com.apple.kernel:"):
            break
        parts = line.split()
        if len(parts) == 3 and all(c in "0123456789abcdefABCDEF" for c in parts[0]):
            addr = int(parts[0], 16)
            by_addr.setdefault(addr, parts[2])
            by_name.setdefault(parts[2], addr)
    return by_addr, by_name


def function_range(syms_by_addr: dict[int, str], name: str) -> tuple[int, int]:
    starts = sorted(syms_by_addr)
    for start, sym in syms_by_addr.items():
        if sym == name:
            return start, next(a for a in starts if a > start)
    raise SystemExit(f"Symbol {name} not found in kernel")


def find_call_in_range(data: bytes, syms_by_addr: dict[int, str], lo: int, hi: int, callee_name: str, occurrence: int = 1) -> tuple[int, int]:
    hits = []
    for va in range(lo, hi, 4):
        w = struct.unpack_from("<I", data, file_offset(va))[0]
        if (w >> 26) == 0b100101:
            d = w & 0x3FFFFFF
            if d & (1 << 25):
                d -= 1 << 26
            tgt = va + d * 4
            if syms_by_addr.get(tgt) == callee_name:
                hits.append((va, tgt))
    if len(hits) < occurrence:
        raise SystemExit(f"range {lo:#x}..{hi:#x} has {len(hits)} call(s) to {callee_name}, not {occurrence}")
    return hits[occurrence - 1]


def find_call(data: bytes, syms_by_addr: dict[int, str], function: str, callee_name: str, occurrence: int = 1) -> tuple[int, int]:
    lo, hi = function_range(syms_by_addr, function)
    return find_call_in_range(data, syms_by_addr, lo, hi, callee_name, occurrence)


def branch(from_va: int, to_va: int) -> int:
    delta = (to_va - from_va) // 4
    if (to_va - from_va) % 4 or not -(1 << 25) <= delta < (1 << 25):
        raise SystemExit(f"Branch out of range: {from_va:#x} -> {to_va:#x}")
    return 0x14000000 | (delta & 0x3FFFFFF)


def call_insn(from_va: int, to_va: int) -> int:
    delta = (to_va - from_va) // 4
    if (to_va - from_va) % 4 or not -(1 << 25) <= delta < (1 << 25):
        raise SystemExit(f"Call out of range: {from_va:#x} -> {to_va:#x}")
    return 0x94000000 | (delta & 0x3FFFFFF)


def decode_branch_target(va: int, word: int, label: str) -> int:
    if (word >> 26) != 0b000101:
        raise SystemExit(f"{label} @ {va:#x} is {word:#010x}, expected unconditional b instruction")
    d = word & 0x3FFFFFF
    if d & (1 << 25):
        d -= 1 << 26
    return va + d * 4


def assemble(source: str, va: int, symbols: dict[str, int], workdir: Path, entry: str = "_start") -> tuple[bytes, dict[str, int]]:
    asm, obj, elf, binary = (workdir / name for name in ("cave.S", "cave.o", "cave.elf", "cave.bin"))
    asm.write_text(source)
    subprocess.run([tool("clang"), "--target=aarch64-none-elf", "-c", str(asm), "-o", str(obj)], check=True)
    subprocess.run(
        [
            tool("ld.lld"),
            f"-Ttext={va:#x}",
            *[f"--defsym={name}={value:#x}" for name, value in symbols.items()],
            "-e",
            entry,
            str(obj),
            "-o",
            str(elf),
        ],
        check=True,
    )
    subprocess.run([tool("llvm-objcopy"), "-O", "binary", str(elf), str(binary)], check=True)
    elf_syms = {
        parts[2]: int(parts[0], 16)
        for line in subprocess.check_output([tool("llvm-nm"), str(elf)], text=True).splitlines()
        if len(parts := line.split()) == 3
    }
    return binary.read_bytes(), elf_syms


def assemble_font(font_dir: Path, va: int, workdir: Path) -> bytes:
    if not (font_dir / "Font.h").is_file():
        raise SystemExit(f"Missing Font.h under {font_dir}")
    font_c = workdir / "font.c"
    font_c.write_text('#include "Font.h"\n__attribute__((section(".text.z_font"))) const unsigned long long gFont[] = GLYPH_FONT;\n')
    obj, elf, binary = (workdir / n for n in ("font.o", "font.elf", "font.bin"))
    subprocess.run(
        [tool("clang"), "--target=aarch64-none-elf", "-ffreestanding", "-fno-pic", "-mcmodel=tiny", "-Oz", f"-I{font_dir}", "-c", str(font_c), "-o", str(obj)],
        check=True,
    )
    script = workdir / "font.ld"
    script.write_text(
        f"SECTIONS {{ . = {va:#x}; .text : {{ *(.text.z_font) }} /DISCARD/ : {{ *(.text*) *(.rodata*) *(.comment) *(.note*) *(.eh_frame*) *(.ARM.*) }} }}\n"
    )
    subprocess.run([tool("ld.lld"), "-T", str(script), "-e", "gFont", str(obj), "-o", str(elf)], check=True)
    subprocess.run([tool("llvm-objcopy"), "-O", "binary", "-j", ".text", str(elf), str(binary)], check=True)
    return binary.read_bytes()


def assemble_panic_screen_extfont(
    source: Path,
    font_dir: Path,
    va: int,
    font_va: int,
    vinfo_va: int,
    symbols_by_name: dict[str, int],
    workdir: Path,
) -> tuple[bytes, int, int, int, int]:
    # Strip the embedded Font.h definition so gFont resolves to font_va in Run 1.
    src_text = source.read_text()
    tail = '#include "Font.h"\n__attribute__((section(".text.z_font"))) const u64 gFont[] = GLYPH_FONT;'
    if src_text.rstrip().endswith(tail):
        stripped = src_text.rstrip()[: -len(tail)] + "\n"
    else:
        raise SystemExit("Unexpected tail in xnu-panic-screen.c; cannot strip embedded gFont cleanly")
    tmp_src = workdir / "panic_extfont.c"
    tmp_src.write_text(stripped)

    definitions = []
    for macro, name, width in (
        ("MAX_MEM", "_max_mem", 8),
        ("PAGE_TOTAL", "_vm_page_pages", 4),
        ("PAGE_FREE", "_vm_page_free_count", 4),
    ):
        addr = symbols_by_name.get(name)
        if addr is None or addr % width or not any(b <= addr and addr + width <= b + s for b, s, _, _ in SEGMENTS):
            raise SystemExit(f"Missing or invalid diagnostic symbol {name}")
        definitions.append(f"-D{macro}={addr:#x}UL")
    text_addr = symbols_by_name.get("_boot_progress_panic_text")
    if text_addr is not None:
        if not any(b <= text_addr and text_addr + 256 <= b + s for b, s, _, _ in SEGMENTS):
            raise SystemExit("Invalid _boot_progress_panic_text")
        definitions.append(f"-DPANIC_TEXT={text_addr:#x}UL")

    obj, elf, binary = (workdir / name for name in ("panic.o", "panic.elf", "panic.bin"))
    subprocess.run(
        [
            tool("clang"),
            "--target=aarch64-none-elf",
            "-ffreestanding",
            "-fno-builtin",
            "-fno-stack-protector",
            "-mgeneral-regs-only",
            "-fno-pic",
            "-mcmodel=tiny",
            "-Oz",
            f"-DVINFO={vinfo_va:#x}UL",
            *definitions,
            f"-I{font_dir}",
            "-c",
            str(tmp_src),
            "-o",
            str(obj),
        ],
        check=True,
    )
    sizes = (
        subprocess.run([tool("llvm-size"), "--format=berkeley", str(obj)], capture_output=True, text=True, check=True)
        .stdout.splitlines()[-1]
        .split()
    )
    if int(sizes[1]) or int(sizes[2]):
        raise SystemExit(f"{source.name} has writable data (data={sizes[1]}, bss={sizes[2]})")

    script = workdir / "panic.ld"
    script.write_text(
        f"SECTIONS {{ . = {va:#x}; .text : {{ *(.text.a_entry) *(.text.a_common) *(.text*) *(.rodata*) }} "
        "/DISCARD/ : { *(.comment) *(.note*) *(.eh_frame*) *(.ARM.*) } }\n"
    )
    subprocess.run(
        [tool("ld.lld"), "-T", str(script), "--defsym", f"gFont={font_va:#x}", "-e", "panic_screen", str(obj), "-o", str(elf)],
        check=True,
    )
    subprocess.run([tool("llvm-objcopy"), "-O", "binary", "-j", ".text", str(elf), str(binary)], check=True)

    load = None
    for line in (
        subprocess.run([tool("llvm-readelf"), "-S", str(elf)], capture_output=True, text=True, check=True)
        .stdout.splitlines()
    ):
        parts = line.replace("[", " ").replace("]", " ").split()
        if len(parts) >= 4 and parts[1] == ".text":
            load = int(parts[3], 16)
    if load is None or load < va:
        raise SystemExit("Cannot determine .text load address in panic.elf")

    elf_syms = {
        parts[2]: int(parts[0], 16)
        for line in subprocess.check_output([tool("llvm-nm"), str(elf)], text=True).splitlines()
        if len(parts := line.split()) == 3
    }
    entry = elf_syms.get("panic_screen")
    common_entry = elf_syms.get("panic_screen_common")
    main_entry = elf_syms.get("panic_screen_main")
    if entry != load:
        raise SystemExit(f"panic_screen at {entry!r} != .text load {load:#x}")
    code = binary.read_bytes()
    if common_entry is None or main_entry is None or not load <= common_entry <= load + len(code) - 8:
        raise SystemExit("panic_screen_common or panic_screen_main missing/out of bounds")
    at = common_entry - load
    if code[at : at + 8] != struct.pack("<II", 0xF9400021, branch(common_entry + 4, main_entry)):
        raise SystemExit("panic_screen_common does not have expected ldr x1,[x1]; b panic_screen_main prologue")
    return code, load, entry, common_entry, main_entry


def build_postmmu_source(vinfo_va: int) -> str:
    a0 = vinfo_va & 0xFFFF
    a1 = (vinfo_va >> 16) & 0xFFFF
    a2 = (vinfo_va >> 32) & 0xFFFF
    a3 = (vinfo_va >> 48) & 0xFFFF

    def call_paint(band: int) -> str:
        lo, hi = COLORS[band]
        return f"  CALL_PAINT {band}, {lo:#x}, {hi:#x}\n"

    return f"""
.text
.macro CALL_PAINT band, lo, hi
  movz w14, #\\lo
  movk w14, #\\hi, lsl #16
  mov x15, #\\band
  adr x13, 100\\@f
  b paint_band_vinfo
100\\@:
.endm

// Shared post-MMU right-edge band painter (rightmost 128 px = 512 B per row):
//   w14 = BGRA color, x15 = band index (3..13), x13 = return PC.
//   Clobbers ONLY x9..x15 (preserves x0..x8, x16..x29, x30, sp).
.global paint_band_vinfo
paint_band_vinfo:
  movz x9, #{a3:#x}, lsl #48
  movk x9, #{a2:#x}, lsl #32
  movk x9, #{a1:#x}, lsl #16
  movk x9, #{a0:#x}
  ldr x10, [x9, #0x10]
  cbz x10, 2f
  ldr w11, [x9, #0x0c]
  cmp w11, #512
  b.lo 2f
  ldr w12, [x9, #0x00]
  lsr w12, w12, #4
  cbz w12, 2f
  mul x15, x15, x12
  mul x15, x15, x11
  add x10, x10, x15
  sub x15, x11, #512
  add x10, x10, x15
0:
  mov x9, #512
1:
  stp w14, w14, [x10], #8
  subs x9, x9, #8
  b.hi 1b
  add x10, x10, x15
  subs w12, w12, #1
  b.hi 0b
  dsb sy
2:
  ret x13

.global stage3
stage3:
  mov x0, #0x300000
  cbnz x21, 1f
{call_paint(3)}1:
  b ret_after_mmu

.global stage4_5
stage4_5:
{call_paint(4)}  bl callee_pe_iokit
{call_paint(5)}  b ret_pe_iokit

.global stage6
stage6:
  bl callee_init_scr
{call_paint(6)}  b ret_init_scr

.global stage7
stage7:
{call_paint(7)}  bl callee_bsd_init
  b ret_bsd_init

.global stage8
stage8:
  bl callee_storage
{call_paint(8)}  b ret_storage

.global stage9
stage9:
  bl callee_iokit_bsd
{call_paint(9)}  b ret_iokit_bsd

.global stage10
stage10:
  bl callee_late_disp
{call_paint(10)}  b ret_late_disp

.global stage11
stage11:
  bl callee_wifi_probe
{call_paint(11)}  b ret_wifi_probe

.global stage12
stage12:
  bl callee_mountroot
{call_paint(12)}  b ret_mountroot

.global stage13
stage13:
{call_paint(13)}  bl callee_load_init
  b ret_load_init
"""


def build_early_exc_source(excepstack_top: int) -> str:
    s0 = excepstack_top & 0xFFFF
    s1 = (excepstack_top >> 16) & 0xFFFF
    s2 = (excepstack_top >> 32) & 0xFFFF
    s3 = (excepstack_top >> 48) & 0xFFFF

    return f"""
.text
.global early_vec_0
early_vec_0:
  stp x16, x17, [sp, #-16]!
  mrs x16, TPIDR_EL1
  cbz x16, 1f
  ldp x16, x17, [sp], #16
  b orig_vec_0
1:
  ldp x16, x17, [sp], #16
  mov x16, #0
  b early_exc_dump

.global early_vec_3
early_vec_3:
  stp x16, x17, [sp, #-16]!
  mrs x16, TPIDR_EL1
  cbz x16, 1f
  ldp x16, x17, [sp], #16
  b orig_vec_3
1:
  ldp x16, x17, [sp], #16
  mov x16, #3
  b early_exc_dump

// el1_sp1_sync immediately clobbers x18 with ELR_EL1, so x18 is safe to test TPIDR_EL1.
.global early_vec_4
early_vec_4:
  mrs x18, TPIDR_EL1
  cbz x18, 1f
  b orig_vec_4
1:
  mov x16, #4
  b early_exc_dump

.global early_vec_7
early_vec_7:
  stp x16, x17, [sp, #-16]!
  mrs x16, TPIDR_EL1
  cbz x16, 1f
  ldp x16, x17, [sp], #16
  b orig_vec_7
1:
  ldp x16, x17, [sp], #16
  mov x16, #7
  b early_exc_dump

.global early_exc_dump
early_exc_dump:
  msr daifset, #15
  mov x10, x0
  mov x11, x1
  mov x12, x30
  mov x13, x29
  // Switch to SPSel=1 so MRS SP_EL0 is architecturally legal even from EL1t,
  // and SP reflects SP_EL1.
  msr SPSel, #1
  mrs x14, SP_EL0
  mov x15, sp
  movz x9, #{s3:#x}, lsl #48
  movk x9, #{s2:#x}, lsl #32
  movk x9, #{s1:#x}, lsl #16
  movk x9, #{s0:#x}
  sub sp, x9, #0x400
  sub sp, sp, #112
  mrs x2, ELR_EL1
  mrs x3, ESR_EL1
  mrs x4, FAR_EL1
  mrs x5, SPSR_EL1
  mrs x6, SCTLR_EL1
  mrs x7, TCR_EL1
  stp x16, x2, [sp, #0]
  stp x3,  x4, [sp, #16]
  stp x5,  x12, [sp, #32]
  stp x14, x15, [sp, #48]
  stp x10, x11, [sp, #64]
  stp x6,  x7, [sp, #80]
  str x13, [sp, #96]
  mov x29, #0
  adr x0, early_exc_fmt
  mov x1, sp
  b panic_screen_main

.balign 4
early_exc_fmt:
  .asciz "EARLY EXC vec=%llx\\nelr=0x%016llx esr=0x%016llx\\nfar=0x%016llx spsr=0x%016llx\\nlr=0x%016llx sp0=0x%016llx\\nsp1=0x%016llx x0=0x%016llx\\nx1=0x%016llx sctlr=0x%016llx\\ntcr=0x%016llx fp=0x%016llx\\n"
"""


def build_modload_lock_source(s_kext_lock_va: int, flag_va: int) -> str:
    sk0 = s_kext_lock_va & 0xFFFF
    sk1 = (s_kext_lock_va >> 16) & 0xFFFF
    sk2 = (s_kext_lock_va >> 32) & 0xFFFF
    sk3 = (s_kext_lock_va >> 48) & 0xFFFF
    fl0 = flag_va & 0xFFFF
    fl1 = (flag_va >> 16) & 0xFFFF
    fl2 = (flag_va >> 32) & 0xFFFF
    fl3 = (flag_va >> 48) & 0xFFFF

    return f"""
.text
.global modload_pre_hook
modload_pre_hook:
  stp x29, x30, [sp, #-32]!
  mov x29, sp
  stp x19, x20, [sp, #16]
  mov x19, x0
  movz x20, #{sk3:#x}, lsl #48
  movk x20, #{sk2:#x}, lsl #32
  movk x20, #{sk1:#x}, lsl #16
  movk x20, #{sk0:#x}
  ldr x20, [x20]
  cbz x20, 1f
  mov x0, x20
  bl callee_rec_lock
1:
  mov x0, x19
  bl callee_io_lock
  movz x9, #{fl3:#x}, lsl #48
  movk x9, #{fl2:#x}, lsl #32
  movk x9, #{fl1:#x}, lsl #16
  movk x9, #{fl0:#x}
  cmp x20, #0
  cset w10, ne
  str w10, [x9]
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #32
  ret

.global modload_post_hook
modload_post_hook:
  stp x29, x30, [sp, #-32]!
  mov x29, sp
  stp x19, x20, [sp, #16]
  movz x9, #{fl3:#x}, lsl #48
  movk x9, #{fl2:#x}, lsl #32
  movk x9, #{fl1:#x}, lsl #16
  movk x9, #{fl0:#x}
  ldr w19, [x9]
  str wzr, [x9]
  bl callee_io_unlock
  cbz w19, 1f
  movz x0, #{sk3:#x}, lsl #48
  movk x0, #{sk2:#x}, lsl #32
  movk x0, #{sk1:#x}, lsl #16
  movk x0, #{sk0:#x}
  ldr x0, [x0]
  cbz x0, 1f
  bl callee_rec_unlock
1:
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #32
  ret
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kernel", type=Path, help="COPY of kernel-patched.macho to patch in place")
    parser.add_argument(
        "--unixnu",
        type=Path,
        default=Path("/home/yuan/shuaji/repos/UniXNU"),
        help="UniXNU checkout providing scripts/xnu-panic-screen.c",
    )
    parser.add_argument(
        "--uefi",
        type=Path,
        default=Path(os.environ.get("UNIXNU_UEFI", "/home/yuan/shuaji/work/uefi-tb375fc")),
        help="Mu-Silicium checkout providing FrameBufferSerialPortLib/Font.h",
    )
    parser.add_argument(
        "--data-uuid",
        default=DEFAULT_DATA_UUID,
        help="Persistent Data APFS volume UUID (36-char ASCII) replacing stale embedded UUID",
    )
    parser.add_argument(
        "--observability-only",
        action="store_true",
        help="Skip legacy binary behavior fixes (vr_open, modload cave, Data UUID, assert_sigp nop) and verify they are already natively built into the kernel; apply only visual bands, panic screen, early exception dumper, and _vc_colors alpha=0xFF.",
    )
    parser.add_argument(
        "--panic-screen-only",
        action="store_true",
        help="Implies --observability-only and installs ONLY pre-MMU FB_SETUP (no band 2), gFont, early_exc, panic_screen, and _vc_colors alpha=0xFF with zero colored boot bands.",
    )
    args = parser.parse_args()
    if args.panic_screen_only:
        args.observability_only = True

    target_data_uuid = args.data_uuid.strip().upper()
    if len(target_data_uuid) != 36 or not target_data_uuid.isascii():
        raise SystemExit(f"Invalid --data-uuid (expected 36 ASCII chars): {args.data_uuid!r}")

    data = bytearray(args.kernel.read_bytes())
    load_segments(data)
    entry_va = unixthread_pc(data)
    syms_by_addr, syms_by_name = kernel_symbols(args.kernel)

    def need_sym(name: str) -> int:
        va = syms_by_name.get(name)
        if va is None:
            raise SystemExit(f"Missing required kernel symbol {name}")
        return va

    start_first_cpu = need_sym("_start_first_cpu")
    bsd_lo = need_sym("_bsd_init")
    bsd_hi = bsd_lo + 0x1200
    panic_va = need_sym("_panic")
    common_va = need_sym("_panic_trap_to_debugger")
    evb_va = need_sym("_ExceptionVectorsBase")
    excepstack_top = need_sym("_excepstack_top")
    assert_sig_va = need_sym("_assert_ml_cpu_signal_is_enabled")
    vc_colors_va = need_sym("_vc_colors")
    s_kext_lock_va = need_sym("__ZL9sKextLock")
    io_lock_va = need_sym("_IOLockLock")
    io_unlock_va = need_sym("_IOLockUnlock")
    rec_lock_va = need_sym("_IORecursiveLockLock")
    rec_unlock_va = need_sym("_IORecursiveLockUnlock")
    pthread_list_mlock_va = need_sym("_pthread_list_mlock")
    vinfo_va = syms_by_name.get("_boot_progress_panic_vinfo") or need_sym("_vinfo")

    def word(va: int) -> int:
        return struct.unpack_from("<I", data, file_offset(va))[0]

    matches = [
        va
        for va in range(start_first_cpu, start_first_cpu + 0x1000, 4)
        if word(va) == 0xD5181000
        and word(va + 4) == 0xD5033FDF
        and word(va + 0x20) == 0xD2A00600
        and word(va + 0x24) == 0xD5181040
    ]
    if len(matches) != 1:
        raise SystemExit(f"Expected 1 SCTLR/ISB/CPACR sequence in _start_first_cpu, found {len(matches)}")
    mmu_enable_va = matches[0]
    after_mmu_va = mmu_enable_va + 0x20

    pe_iokit_va, pe_iokit_target = find_call(data, syms_by_addr, "_kernel_bootstrap_thread", "_PE_init_iokit", 1)
    init_scr_va, init_scr_target = find_call(data, syms_by_addr, "_kernel_bootstrap_thread", "_initialize_screen", 1)
    bsd_init_call_va, bsd_init_target = find_call(data, syms_by_addr, "_kernel_bootstrap_thread", "_bsd_init", 1)
    storage_va, storage_target = find_call_in_range(data, syms_by_addr, bsd_lo, bsd_hi, "_native_source_storage_start", 1)
    iokit_bsd_va, iokit_bsd_target = find_call_in_range(data, syms_by_addr, bsd_lo, bsd_hi, "_IOKitBSDInit", 1)
    late_disp_va, late_disp_target = find_call_in_range(data, syms_by_addr, bsd_lo, bsd_hi, "_native_legacy_display_late_probe", 1)
    wifi_probe_va, wifi_probe_target = find_call_in_range(data, syms_by_addr, bsd_lo, bsd_hi, "_tb375fc_wifi_probe", 1)
    mountroot_va, mountroot_target = find_call_in_range(data, syms_by_addr, bsd_lo, bsd_hi, "_vfs_mountroot", 1)
    load_init_va, load_init_target = find_call_in_range(data, syms_by_addr, bsd_lo, bsd_hi, "_load_init_program", 1)

    if not (pe_iokit_va < init_scr_va < bsd_init_call_va):
        raise SystemExit("Unexpected _kernel_bootstrap_thread call order")
    if not (storage_va < mountroot_va < iokit_bsd_va < late_disp_va < wifi_probe_va < load_init_va):
        raise SystemExit("Unexpected _bsd_init call order")

    if not args.observability_only:
        vr_open_call_va, vr_open_target = find_call(data, syms_by_addr, "_native_source_root_policies_load", "_vr_open", 1)
        vr_open_hdr_va = need_sym("_vr_open_header")
        vr_open_delta = vr_open_hdr_va - vr_open_call_va
        if vr_open_delta % 4 or not -(1 << 25) <= (vr_open_delta // 4) < (1 << 25):
            raise SystemExit(f"bl _vr_open_header out of range: {vr_open_call_va:#x} -> {vr_open_hdr_va:#x}")
        orig_vr_open_insn = word(vr_open_call_va)
        bl_vr_open_hdr = 0x94000000 | ((vr_open_delta // 4) & 0x3FFFFFF)

        pre_lock_call_va, _ = find_call(data, syms_by_addr, "__ZN11OSMetaClass10preModLoadEPKc", "_IOLockLock", 1)
        post_unlock_call_va, _ = find_call(data, syms_by_addr, "__ZN11OSMetaClass11postModLoadEPv", "_IOLockUnlock", 1)
        if word(pre_lock_call_va - 4) != 0xF940A500:
            raise SystemExit(f"preModLoad {pre_lock_call_va - 4:#x} is {word(pre_lock_call_va - 4):#010x}, expected 0xf940a500 (ldr x0, [x8, #328])")
        if word(post_unlock_call_va - 4) != 0xF940A500:
            raise SystemExit(f"postModLoad {post_unlock_call_va - 4:#x} is {word(post_unlock_call_va - 4):#010x}, expected 0xf940a500 (ldr x0, [x8, #328])")
        if pthread_list_mlock_va + 8 > MODLOAD_FLAG_VA:
            raise SystemExit(f"MODLOAD_FLAG_VA {MODLOAD_FLAG_VA:#x} overlaps _pthread_list_mlock {pthread_list_mlock_va:#x}")
        if any(data[file_offset(MODLOAD_FLAG_VA) : file_offset(MODLOAD_FLAG_VA) + 16]):
            raise SystemExit(f"MODLOAD_FLAG_VA {MODLOAD_FLAG_VA:#x} is not all zero")

        stale_uuid_count = data.count(STALE_DATA_UUID)
        if stale_uuid_count != 1:
            raise SystemExit(f"Expected exactly 1 occurrence of stale Data UUID {STALE_DATA_UUID.decode()}, found {stale_uuid_count}")
        uuid_fo = data.index(STALE_DATA_UUID + b"\x00")
        if bytes(data[uuid_fo : uuid_fo + 37]) != STALE_DATA_UUID + b"\x00":
            raise SystemExit(f"Stale Data UUID at {uuid_fo:#x} is not NUL-terminated")
    else:
        vr_open_hdr_call_va, vr_open_hdr_target = find_call(data, syms_by_addr, "_native_source_root_policies_load", "_vr_open_header", 1)
        osk_lock_va = need_sym("_OSKextLockForModLoad")
        osk_unlock_va = need_sym("_OSKextUnlockForModLoad")
        if (target_data_uuid.encode("ascii") + b"\x00") not in data:
            raise SystemExit(f"Native Data UUID {target_data_uuid} missing from kernel")
        if STALE_DATA_UUID in data:
            raise SystemExit(f"Stale Data UUID {STALE_DATA_UUID.decode()} still present in kernel")
        if "_assert_ml_cpu_signal_is_enabled.__desc_3U" in syms_by_name:
            raise SystemExit("_assert_ml_cpu_signal_is_enabled.__desc_3U still present in kernel")

    expected_vc_colors = [
        0x00000000,
        0x00FF0000,
        0x0000FF00,
        0x00FFFF00,
        0x000000FF,
        0x00FF00FF,
        0x0000FFFF,
        0x00FFFFFF,
    ]
    for idx, want in enumerate(expected_vc_colors):
        cva = vc_colors_va + idx * 16 + 8
        if word(cva) != want:
            raise SystemExit(f"_vc_colors[{idx}][2] @ {cva:#x} holds {word(cva):#010x}, expected {want:#010x}")

    expected = {
        entry_va: branch(entry_va, start_first_cpu),
        mmu_enable_va: 0xD5181000,
        after_mmu_va: 0xD2A00600,
    }
    if not args.observability_only:
        expected.update({
            assert_sig_va + 0x00: 0xD503237F, # pacibsp
            assert_sig_va + 0x0C: 0x34000100, # cbz w0, #32 -> +0x2C
            assert_sig_va + 0x24: 0x36F80068, # tbz w8, #31, #12 -> +0x30 (expected_enabled==TRUE intact)
            assert_sig_va + 0x2C: 0x14000003, # b #12 -> +0x38 (expected_enabled==FALSE check)
            assert_sig_va + 0x30: 0xA8C17BFD, # ldp x29, x30, [sp], #16
            assert_sig_va + 0x34: 0xD65F0FFF, # retab
        })
    for va, want in expected.items():
        if word(va) != want:
            raise SystemExit(f"{va:#x} holds {word(va):#010x}, expected {want:#010x}")

    if word(panic_va) in (0, 0xFFFFFFFF) or word(common_va) in (0, 0xFFFFFFFF):
        raise SystemExit("Invalid _panic or _panic_trap_to_debugger instruction")

    vec_slots = [
        (0, 0x000, "EL1_SP0_Sync"),
        (3, 0x180, "EL1_SP0_SError"),
        (4, 0x200, "EL1_SP1_Sync"),
        (7, 0x380, "EL1_SP1_SError"),
    ]
    vec_orig_targets = {
        vid: decode_branch_target(evb_va + off, word(evb_va + off), label)
        for vid, off, label in vec_slots
    }

    # Verify BOTH zero padding runs are completely zero before touching anything.
    if any(data[file_offset(entry_va + STAGE1_REL) : file_offset(entry_va + RUN1_END_REL)]):
        raise SystemExit(f"Run 1 padding {entry_va + STAGE1_REL:#x}..{entry_va + RUN1_END_REL:#x} is not all zero")
    if any(data[file_offset(entry_va + PANIC_REL) : file_offset(entry_va + PANIC_END_REL)]):
        raise SystemExit(f"Run 2 padding {entry_va + PANIC_REL:#x}..{entry_va + PANIC_END_REL:#x} is not all zero")

    # T1SZ=26 (38-bit VA): L1 index = (va & 0x3FFFFFFFFF) >> 30.
    # Kernel TTBR1 L1 sits at x25 + 0x1000.
    l1idx = (vinfo_va & 0x3FFFFFFFFF) >> 30
    k1off = 0x1000 + l1idx * 8
    slot_va = vinfo_va & ~0x3FFFFFFF
    assert l1idx == 0xC0 and k1off == 0x1600, f"Unexpected 38-bit L1 index/offset: idx={l1idx:#x} k1off={k1off:#x}"

    stage1_va = entry_va + STAGE1_REL
    stage2_va = entry_va + STAGE2_REL
    postmmu_va = entry_va + POSTMMU_REL
    font_va = entry_va + FONT_REL
    early_exc_va = entry_va + EARLY_EXC_REL
    modload_va = entry_va + MODLOAD_REL
    panic_cave_va = entry_va + PANIC_REL
    panic_end_va = entry_va + PANIC_END_REL

    with tempfile.TemporaryDirectory(prefix="boe-diag3-probe-") as td:
        work = Path(td)
        font_dir = args.uefi / "Silicon/Silicium/SiliciumPkg/Library/FrameBufferSerialPortLib"

        def build_and_check(src: str, va: int, syms: dict[str, int], limit: int, label: str, entry: str = "_start") -> tuple[bytes, dict[str, int]]:
            code, elf_syms = assemble(src, va, syms, work, entry=entry)
            if len(code) > limit:
                raise SystemExit(f"{label} too large: {len(code):#x} B > limit {limit:#x} B")
            return code, elf_syms

        # Stage 1: Blue band 1 at _start (MMU off) — skipped in --panic-screen-only mode
        if not args.panic_screen_only:
            c1, _ = build_and_check(
                ".text\n.global _start\n_start:\n"
                + PAINT_PREMMU.format(args="x0", band=1, lo=f"{COLORS[1][0]:#x}", hi=f"{COLORS[1][1]:#x}")
                + "  b target\n",
                stage1_va,
                {"target": start_first_cpu},
                STAGE1_LIMIT,
                "stage1",
            )

        # Stage 2: (Optional magenta band 2 +) Cave B2 pre-MMU vinfo fill & 24 MiB TTBR1 FB mapping
        # Guard with cbnz x21, 10f so secondary cores (_start_cpu) and idle wakeups
        # (_resume_idle_cpu) do NOT repaint the cleared screen or clobber live _vinfo/PTs.
        stage2_band = "" if args.panic_screen_only else PAINT_PREMMU.format(
            args="x20", band=2, lo=f"{COLORS[2][0]:#x}", hi=f"{COLORS[2][1]:#x}"
        )
        c2, _ = build_and_check(
            ".text\n.global _start\n_start:\n"
            "  cbnz x21, 10f\n"
            + stage2_band
            + FB_SETUP.format(
                a0=f"{vinfo_va & 0xFFFF:#x}",
                a1=f"{(vinfo_va >> 16) & 0xFFFF:#x}",
                a2=f"{(vinfo_va >> 32) & 0xFFFF:#x}",
                a3=f"{(vinfo_va >> 48) & 0xFFFF:#x}",
                k1off=f"{k1off:#x}",
                s2=f"{(slot_va >> 32) & 0xFFFF:#x}",
                s3=f"{(slot_va >> 48) & 0xFFFF:#x}",
            ),
            stage2_va,
            {"target": mmu_enable_va + 4},
            STAGE2_LIMIT,
            "stage2+B2" if not args.panic_screen_only else "stage2_fb_only",
        )

        # Post-MMU shared painter + bands 3..13 — skipped in --panic-screen-only mode
        if not args.panic_screen_only:
            postmmu_code, postmmu_syms = build_and_check(
                build_postmmu_source(vinfo_va),
                postmmu_va,
                {
                    "ret_after_mmu": after_mmu_va + 4,
                    "callee_pe_iokit": pe_iokit_target,
                    "ret_pe_iokit": pe_iokit_va + 4,
                    "callee_init_scr": init_scr_target,
                    "ret_init_scr": init_scr_va + 4,
                    "callee_bsd_init": bsd_init_target,
                    "ret_bsd_init": bsd_init_call_va + 4,
                    "callee_storage": storage_target,
                    "ret_storage": storage_va + 4,
                    "callee_iokit_bsd": iokit_bsd_target,
                    "ret_iokit_bsd": iokit_bsd_va + 4,
                    "callee_late_disp": late_disp_target,
                    "ret_late_disp": late_disp_va + 4,
                    "callee_wifi_probe": wifi_probe_target,
                    "ret_wifi_probe": wifi_probe_va + 4,
                    "callee_mountroot": mountroot_target,
                    "ret_mountroot": mountroot_va + 4,
                    "callee_load_init": load_init_target,
                    "ret_load_init": load_init_va + 4,
                },
                POSTMMU_LIMIT,
                "postmmu(bands3..13)",
                entry="paint_band_vinfo",
            )

        font_blob = assemble_font(font_dir, font_va, work)
        if len(font_blob) > FONT_LIMIT:
            raise SystemExit(f"font blob too large: {len(font_blob):#x} B > limit {FONT_LIMIT:#x} B")

        p_code, p_load, p_entry, p_common, p_main = assemble_panic_screen_extfont(
            args.unixnu / "scripts/xnu-panic-screen.c",
            font_dir,
            panic_cave_va,
            font_va,
            vinfo_va,
            syms_by_name,
            work,
        )
        if p_load + len(p_code) > panic_end_va:
            raise SystemExit(f"panic screen ({len(p_code):#x} B at {p_load:#x}) exceeds {panic_end_va:#x}")

        exc_code, exc_syms = build_and_check(
            build_early_exc_source(excepstack_top),
            early_exc_va,
            {
                "orig_vec_0": vec_orig_targets[0],
                "orig_vec_3": vec_orig_targets[3],
                "orig_vec_4": vec_orig_targets[4],
                "orig_vec_7": vec_orig_targets[7],
                "panic_screen_main": p_main,
            },
            EARLY_EXC_LIMIT,
            "early_exc",
            entry="early_vec_0",
        )

        if not args.observability_only:
            modload_code, modload_syms = build_and_check(
                build_modload_lock_source(s_kext_lock_va, MODLOAD_FLAG_VA),
                modload_va,
                {
                    "callee_rec_lock": rec_lock_va,
                    "callee_io_lock": io_lock_va,
                    "callee_io_unlock": io_unlock_va,
                    "callee_rec_unlock": rec_unlock_va,
                },
                MODLOAD_LIMIT,
                "modload_lock",
                entry="modload_pre_hook",
            )

    def place(va: int, blob: bytes, label: str) -> None:
        fo = file_offset(va)
        if any(data[fo : fo + len(blob)]):
            raise SystemExit(f"{label} overlaps non-zero bytes at {va:#x}")
        data[fo : fo + len(blob)] = blob

    if not args.panic_screen_only:
        place(stage1_va, c1, "stage1")
    place(stage2_va, c2, "stage2_fb_only" if args.panic_screen_only else "stage2+B2")
    if not args.panic_screen_only:
        place(postmmu_va, postmmu_code, "postmmu")
    place(font_va, font_blob, "font")
    place(early_exc_va, exc_code, "early_exc")
    if not args.observability_only:
        place(modload_va, modload_code, "modload_lock")
    place(p_load, p_code, "panic_screen")

    if not args.panic_screen_only:
        struct.pack_into("<I", data, file_offset(entry_va), branch(entry_va, stage1_va))
    struct.pack_into("<I", data, file_offset(mmu_enable_va), branch(mmu_enable_va, stage2_va))
    if not args.panic_screen_only:
        struct.pack_into("<I", data, file_offset(after_mmu_va), branch(after_mmu_va, postmmu_syms["stage3"]))
        struct.pack_into("<I", data, file_offset(pe_iokit_va), branch(pe_iokit_va, postmmu_syms["stage4_5"]))
        struct.pack_into("<I", data, file_offset(init_scr_va), branch(init_scr_va, postmmu_syms["stage6"]))
        struct.pack_into("<I", data, file_offset(bsd_init_call_va), branch(bsd_init_call_va, postmmu_syms["stage7"]))
        struct.pack_into("<I", data, file_offset(storage_va), branch(storage_va, postmmu_syms["stage8"]))
        struct.pack_into("<I", data, file_offset(iokit_bsd_va), branch(iokit_bsd_va, postmmu_syms["stage9"]))
        struct.pack_into("<I", data, file_offset(late_disp_va), branch(late_disp_va, postmmu_syms["stage10"]))
        struct.pack_into("<I", data, file_offset(wifi_probe_va), branch(wifi_probe_va, postmmu_syms["stage11"]))
        struct.pack_into("<I", data, file_offset(mountroot_va), branch(mountroot_va, postmmu_syms["stage12"]))
        struct.pack_into("<I", data, file_offset(load_init_va), branch(load_init_va, postmmu_syms["stage13"]))
    if not args.observability_only:
        struct.pack_into("<I", data, file_offset(vr_open_call_va), bl_vr_open_hdr)
        struct.pack_into("<I", data, file_offset(pre_lock_call_va), call_insn(pre_lock_call_va, modload_syms["modload_pre_hook"]))
        struct.pack_into("<I", data, file_offset(post_unlock_call_va), call_insn(post_unlock_call_va, modload_syms["modload_post_hook"]))
        data[uuid_fo : uuid_fo + 36] = target_data_uuid.encode("ascii")
        struct.pack_into("<I", data, file_offset(assert_sig_va + 0x2C), 0xD503201F)  # nop
    struct.pack_into("<I", data, file_offset(panic_va), branch(panic_va, p_entry))
    struct.pack_into("<I", data, file_offset(common_va), branch(common_va, p_common))
    for idx, orig in enumerate(expected_vc_colors):
        struct.pack_into("<I", data, file_offset(vc_colors_va + idx * 16 + 8), orig | 0xFF000000)

    for vid, off, _ in vec_slots:
        struct.pack_into("<I", data, file_offset(evb_va + off), branch(evb_va + off, exc_syms[f"early_vec_{vid}"]))

    args.kernel.write_bytes(data)
    margin = panic_end_va - (p_load + len(p_code))
    if args.panic_screen_only:
        print(f"patched {args.kernel.name} (panic-screen-only: FB_SETUP + gFont + early_exc + panic screen + _vc_colors alpha=0xFF, ZERO visual boot bands):")
        print(f"  native verified   data_uuid={target_data_uuid}, _OSKextLockForModLoad={osk_lock_va:#x}, _OSKextUnlockForModLoad={osk_unlock_va:#x}")
        print(f"  native verified   _native_source_root_policies_load ({vr_open_hdr_call_va:#x}) -> _vr_open_header ({vr_open_hdr_target:#x})")
        print(f"  native verified   _assert_ml_cpu_signal_is_enabled.__desc_3U absent")
    elif args.observability_only:
        print(f"patched {args.kernel.name} (observability-only: _vc_colors alpha=0xFF + right-edge late-probe bands 3..13 + early_exc + panic screen):")
        print(f"  native verified   data_uuid={target_data_uuid}, _OSKextLockForModLoad={osk_lock_va:#x}, _OSKextUnlockForModLoad={osk_unlock_va:#x}")
        print(f"  native verified   _native_source_root_policies_load ({vr_open_hdr_call_va:#x}) -> _vr_open_header ({vr_open_hdr_target:#x})")
        print(f"  native verified   _assert_ml_cpu_signal_is_enabled.__desc_3U absent")
    else:
        print(f"patched {args.kernel.name} (diag10, Data UUID + modload sKextLock order + vroot vr_open_header + _vc_colors alpha=0xFF + right-edge late-probe bands 3..13 + assert_sigp nop):")
        print(f"  data_uuid fix     __TEXT.__cstring ({uuid_fo:#x}): {STALE_DATA_UUID.decode()} -> {target_data_uuid}")
        print(f"  modload_lock      cave       @ {modload_va:#x} ({len(modload_code):#x}/{MODLOAD_LIMIT:#x} B, sKextLock={s_kext_lock_va:#x}, flag={MODLOAD_FLAG_VA:#x})")
        print(f"    preModLoad      bl hook    ({pre_lock_call_va:#x}) -> {modload_syms['modload_pre_hook']:#x} (rec_lock={rec_lock_va:#x}, io_lock={io_lock_va:#x})")
        print(f"    postModLoad     bl hook    ({post_unlock_call_va:#x}) -> {modload_syms['modload_post_hook']:#x} (io_unlock={io_unlock_va:#x}, rec_unlock={rec_unlock_va:#x})")
        print(f"  vroot fix         _native_source_root_policies_load ({vr_open_call_va:#x}): {orig_vr_open_insn:#010x} -> {bl_vr_open_hdr:#010x} (bl _vr_open {vr_open_target:#x} -> bl _vr_open_header {vr_open_hdr_va:#x})")
        print(f"  sigp race fix     _assert_ml_cpu_signal_is_enabled+0x2c ({assert_sig_va + 0x2C:#x}): 0x14000003 -> 0xd503201f (nop)")
    print(f"  vc_colors fix     _vc_colors[0..7][2] ({vc_colors_va:#x}): 0x00xxxxxx -> 0xFFxxxxxx (opaque white-on-black)")
    if args.panic_screen_only:
        print(f"  stage2_fb_only    SCTLR      ({mmu_enable_va:#x}) -> {stage2_va:#x} ({len(c2):#x}/{STAGE2_LIMIT:#x} B, k1off={k1off:#x}, slot_va={slot_va:#x}, NO band 2)")
    else:
        print(f"  band 1  blue      _start     ({entry_va:#x}) -> {stage1_va:#x} ({len(c1):#x}/{STAGE1_LIMIT:#x} B)")
        print(f"  band 2  mag+B2    SCTLR      ({mmu_enable_va:#x}) -> {stage2_va:#x} ({len(c2):#x}/{STAGE2_LIMIT:#x} B, k1off={k1off:#x}, slot_va={slot_va:#x})")
        print(f"  postmmu shared    painter    @ {postmmu_va:#x} ({len(postmmu_code):#x}/{POSTMMU_LIMIT:#x} B, rightmost 128 px)")
        print(f"    band 3  yellow    AFTER_MMU  ({after_mmu_va:#x}) -> {postmmu_syms['stage3']:#x}")
        print(f"    band 4/5 cyn/wht  PE_iokit   ({pe_iokit_va:#x}) -> {postmmu_syms['stage4_5']:#x} (callee={pe_iokit_target:#x})")
        print(f"    band 6  orange    init_scr   ({init_scr_va:#x}) -> {postmmu_syms['stage6']:#x} (callee={init_scr_target:#x})")
        print(f"    band 7  red       bsd_init   ({bsd_init_call_va:#x}) -> {postmmu_syms['stage7']:#x} (callee={bsd_init_target:#x})")
        print(f"    band 8  lime      storage    ({storage_va:#x}) -> {postmmu_syms['stage8']:#x} (callee={storage_target:#x})")
        print(f"    band 9  purple    IOKitBSD   ({iokit_bsd_va:#x}) -> {postmmu_syms['stage9']:#x} (callee={iokit_bsd_target:#x})")
        print(f"    band 10 sky blue  late_disp  ({late_disp_va:#x}) -> {postmmu_syms['stage10']:#x} (callee={late_disp_target:#x})")
        print(f"    band 11 pink      wifi_probe ({wifi_probe_va:#x}) -> {postmmu_syms['stage11']:#x} (callee={wifi_probe_target:#x})")
        print(f"    band 12 gold      mountroot  ({mountroot_va:#x}) -> {postmmu_syms['stage12']:#x} (callee={mountroot_target:#x})")
        print(f"    band 13 mint      load_init  ({load_init_va:#x}) -> {postmmu_syms['stage13']:#x} (callee={load_init_target:#x})")
    print(f"  font              gFont      -> {font_va:#x} ({len(font_blob):#x}/{FONT_LIMIT:#x} B)")
    print(f"  early_exc         TPIDR==0   @ {early_exc_va:#x} ({len(exc_code):#x}/{EARLY_EXC_LIMIT:#x} B, excepstack_top={excepstack_top:#x})")
    for vid, off, label in vec_slots:
        print(f"    vec {vid} {label:14s} ({evb_va + off:#x}) -> {exc_syms[f'early_vec_{vid}']:#x} (orig={vec_orig_targets[vid]:#x})")
    print(f"  panic screen      _panic     ({panic_va:#x}) -> {p_entry:#x} (main={p_main:#x}, {len(p_code):#x} B, margin {margin} B before {panic_end_va:#x})")
    print(f"  panic common      funnel     ({common_va:#x}) -> {p_common:#x}")
    print(f"  vinfo             {vinfo_va:#x}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
