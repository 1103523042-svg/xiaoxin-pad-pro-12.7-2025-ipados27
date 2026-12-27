#!/usr/bin/env python3
"""Reconstructed stage4-drivers/build-stage4-drivers.py interface for TB375FC iPadOS 27.0.1 (24A446).

Env-overridable paths (no hardcoded developer home directories):
  TB375FC_UNIXNU_DIR    UniXNU checkout root (default: auto-detected)
  TB375FC_OBJ_DIR       XNU DEVELOPMENT_ARM64_BCM2837 object/json directory
  TB375FC_ORIG_CLASSES  Optional original-classes JSON metadata path
  TB375FC_TMP_DIR       Temp directory for generated headers (default: ./.stage4-tmp)
  LLVM_BIN              Optional directory containing llvm-objcopy / llvm-ar / llvm-nm / llvm-objdump
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys


def _default_unixnu_dir() -> Path:
    env = os.environ.get("TB375FC_UNIXNU_DIR")
    if env:
        return Path(env)
    for candidate in (
        Path("/home/yuan/shuaji/repos/UniXNU"),
        Path(__file__).resolve().parents[3] / "repos/UniXNU",
        Path(__file__).resolve().parents[2] / "framework",
    ):
        if (candidate / "kits/XnuPrelink/kc_image.py").is_file():
            return candidate
    return Path("/home/yuan/shuaji/repos/UniXNU")


UNIXNU_DIR = _default_unixnu_dir()
OBJ_DIR = Path(os.environ.get("TB375FC_OBJ_DIR", str(UNIXNU_DIR / "out/tb375fc/ipados-27.0.1-24A446/tb375fc/tree/build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837")))
ORIG_CLASSES_PATH = Path(os.environ.get("TB375FC_ORIG_CLASSES", str(Path(__file__).resolve().parent / "orig-classes-24A446.json")))
TMP_DIR = Path(os.environ.get("TB375FC_TMP_DIR", str(Path.cwd() / ".stage4-tmp")))

PRELINK_SLIDE = 0x000001F000000000
_SLID_THRESHOLD = 0xFFFFFFF000000000

os.environ.setdefault("UNIXNU_XNU_ARCH", "arm64e")
os.environ.setdefault("UNIXNU_IOS_VERSION", "27.0")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


Image = _load_module("_unixnu_kc_image", UNIXNU_DIR / "kits/XnuPrelink/kc_image.py").Image
KERNEL_TARGET = _load_module("_unixnu_kernel_target", UNIXNU_DIR / "scripts/kernel_target.py")

DEFERRED_METACLASS_HEADER = """#pragma once
#include <libkern/c++/OSMetaClass.h>
#include <libkern/c++/OSSymbol.h>
static inline const OSMetaClass *stage4_lookup_metaclass(const char *name) {
    const OSSymbol *sym = OSSymbol::withCStringNoCopy(name);
    const OSMetaClass *mc = sym ? OSMetaClass::getMetaClassWithName(sym) : nullptr;
    if (sym) sym->release();
    return mc;
}
#undef OSDefineMetaClassWithInit
#define OSDefineMetaClassWithInit(className, superclassName, init) \\
    className::MetaClass className::gMetaClass; \\
    const OSMetaClass * const className::metaClass = &className::gMetaClass; \\
    const OSMetaClass * const className::superClass = nullptr; \\
    className::className(const OSMetaClass *meta) : superclassName(meta) { } \\
    className::~className() { } \\
    const OSMetaClass * className::getMetaClass() const { return &gMetaClass; }
#undef OSMetaClassConstructorInit
#define OSMetaClassConstructorInit(className, superclassName, init) \\
    className::MetaClass::MetaClass() \\
    : OSMetaClass(#className, stage4_lookup_metaclass(#superclassName), sizeof(className)) \\
    { init; }
#undef OSMetaClassConstructorInitWithZone
#define OSMetaClassConstructorInitWithZone(className, superclassName, init, zflags) \\
    declareZone(className) \\
    className::MetaClass::MetaClass() \\
    : OSMetaClass(#className, stage4_lookup_metaclass(#superclassName), sizeof(className), &(className##_zone), nullptr, zflags) \\
    { init; }
"""


def llvm_tool(name: str) -> str:
    """Locate an LLVM binary (llvm-objcopy, llvm-objdump, llvm-ar, llvm-nm, etc.)."""
    candidates: list[Path] = []
    env_bin = os.environ.get("LLVM_BIN")
    if env_bin:
        candidates.append(Path(env_bin) / name)
    for prefix in ("/opt/homebrew/opt/llvm/bin", "/usr/local/opt/llvm/bin"):
        candidates.append(Path(prefix) / name)
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    found = shutil.which(name)
    if found:
        return found
    if platform.system() == "Darwin":
        res = subprocess.run(["xcrun", "--find", name], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    raise FileNotFoundError(f"Could not locate LLVM tool {name!r}")


def load_compile_record(rel: str) -> dict:
    """Load a single XNU compile-command JSON record relative to OBJ_DIR."""
    path = OBJ_DIR / rel
    raw = path.read_text()
    rec, _ = json.JSONDecoder().raw_decode(raw)
    if isinstance(rec, list):
        rec = rec[0]
    if not isinstance(rec, dict) or "arguments" not in rec:
        raise ValueError(f"Invalid compile record in {path}")
    return rec


def build_compile_command(
    rec: dict,
    src: Path,
    out: Path,
    extra_flags: list[str] | tuple[str, ...] = (),
    prepend_flags: list[str] | tuple[str, ...] = (),
    append_flags: list[str] | tuple[str, ...] = (),
    drop_prefixes: tuple[str, ...] = (),
) -> list[str]:
    """Rewrite a compile_commands JSON record for an isolated source/output path."""
    args = list(rec["arguments"])
    if not args:
        raise ValueError("Compile record has empty arguments")
    rec_file = rec.get("file", "")
    rec_out = rec.get("output", "")
    cmd = [args[0], *prepend_flags]
    skip_next = False
    for tok in args[1:]:
        if skip_next:
            skip_next = False
            continue
        if tok in ("-MF", "-MT", "-MQ", "-MJ"):
            skip_next = True
            continue
        if tok in ("-MD", "-MMD", "-MP"):
            continue
        if tok == "-o":
            cmd.extend(["-o", str(out)])
            skip_next = True
            continue
        if drop_prefixes and any(tok.startswith(pfx) for pfx in drop_prefixes):
            continue
        if rec_file and tok == rec_file:
            cmd.append(str(src))
        elif rec_out and tok == rec_out:
            cmd.append(str(out))
        else:
            cmd.append(tok)
    if "-o" not in cmd:
        cmd.extend(["-o", str(out)])
    cmd.extend(extra_flags)
    cmd.extend(append_flags)
    return cmd


def compile_obj(
    rec: dict,
    src: Path,
    out: Path,
    extra_flags: list[str] | tuple[str, ...] = (),
) -> Path:
    """Compile src into an arm64e iOS 27.0 Mach-O object using rec's flags + extra_flags."""
    src_p, out_p = Path(src), Path(out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_compile_command(rec, src_p, out_p, extra_flags=extra_flags)
    cwd = rec.get("directory") or str(OBJ_DIR)
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Compile failed for {src_p.name}:\n{res.stderr}\n{res.stdout}")
    KERNEL_TARGET.check_object(out_p.read_bytes(), out_p.name)
    return out_p


def assemble_bindings(asm_path: Path, obj_path: Path) -> Path:
    """Assemble a .S BTI/N_ABS binding file into an arm64e iOS 27.0 Mach-O object."""
    asm_p, obj_p = Path(asm_path), Path(obj_path)
    obj_p.parent.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Darwin":
        cmd = ["xcrun", "clang", "-arch", "arm64e", f"-mtargetos=ios{KERNEL_TARGET.IOS_VERSION}", "-c", str(asm_p), "-o", str(obj_p)]
    else:
        cmd = ["clang", f"--target={KERNEL_TARGET.TRIPLE}", "-c", str(asm_p), "-o", str(obj_p)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Assemble failed for {asm_p.name}:\n{res.stderr}\n{res.stdout}")
    KERNEL_TARGET.check_object(obj_p.read_bytes(), obj_p.name)
    return obj_p


def write_deferred_metaclass_header(out_dir: Path | None = None) -> Path:
    """Write stage4_deferred_metaclass.h and return its path."""
    target_dir = Path(out_dir) if out_dir is not None else TMP_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    hdr = target_dir / "stage4_deferred_metaclass.h"
    hdr.write_text(DEFERRED_METACLASS_HEADER)
    return hdr


def parse_object_vtable(
    obj_bytes: bytes,
    vtable_sym: str,
) -> tuple[list[tuple[str, int, int]], int, int, int, int]:
    """Parse a __ZTV* vtable from a 64-bit Mach-O relocatable .o.

    Returns (compiled, vt_va, symoff, symcount, stroff), where each entry of
    `compiled` is (symbol_name, raw_qword, reloc_word_file_off).
    """
    magic, cpu, _, kind, ncmds, _ = struct.unpack_from("<6I", obj_bytes, 0)
    if magic != 0xFEEDFACF or cpu != 0x100000C or kind != 1:
        raise ValueError(f"Expected 64-bit ARM Mach-O object (MH_OBJECT), got magic={magic:#x} cpu={cpu:#x} kind={kind}")

    sections: list[dict] = []
    symtab_info = None
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", obj_bytes, off)
        if cmd == 0x19:  # LC_SEGMENT_64
            nsects, = struct.unpack_from("<I", obj_bytes, off + 64)
            for idx in range(nsects):
                s = off + 72 + 80 * idx
                sname = obj_bytes[s : s + 16].split(b"\x00", 1)[0].decode("latin1")
                segname = obj_bytes[s + 16 : s + 32].split(b"\x00", 1)[0].decode("latin1")
                sva, ssz, sfo, _align, reloff, nreloc = struct.unpack_from("<QQIIII", obj_bytes, s + 32)
                sections.append({
                    "name": sname,
                    "segment": segname,
                    "va": sva,
                    "size": ssz,
                    "fileoff": sfo,
                    "reloff": reloff,
                    "nreloc": nreloc,
                })
        elif cmd == 0x02:  # LC_SYMTAB
            symtab_info = struct.unpack_from("<4I", obj_bytes, off + 8)
        off += cmdsize

    if symtab_info is None:
        raise ValueError("Mach-O object missing LC_SYMTAB")
    symoff, symcount, stroff, _strsize = symtab_info

    def sym_name_at(strx: int) -> str:
        at = stroff + strx
        end = obj_bytes.index(b"\x00", at)
        return obj_bytes[at:end].decode("utf-8", errors="replace")

    sym_names: list[str] = []
    vt_va: int | None = None
    vt_sect: int | None = None
    defined_in_sect: dict[int, list[int]] = {}
    for idx in range(symcount):
        strx, n_type, n_sect, _n_desc, n_value = struct.unpack_from("<IBBHQ", obj_bytes, symoff + 16 * idx)
        nm = sym_name_at(strx)
        sym_names.append(nm)
        if (n_type & 0xE0) == 0 and (n_type & 0x0E) == 0x0E and n_sect > 0:
            defined_in_sect.setdefault(n_sect, []).append(n_value)
            if nm == vtable_sym:
                vt_va = n_value
                vt_sect = n_sect

    if vt_va is None or vt_sect is None:
        raise KeyError(f"Vtable symbol {vtable_sym!r} not found in object")
    sec = sections[vt_sect - 1]
    sva, ssz, sfo, reloff, nreloc = sec["va"], sec["size"], sec["fileoff"], sec["reloff"], sec["nreloc"]
    next_vas = sorted(v for v in defined_in_sect.get(vt_sect, []) if v > vt_va)
    vt_end = next_vas[0] if next_vas else (sva + ssz)
    if vt_end < vt_va + 16:
        raise ValueError(f"Vtable {vtable_sym!r} too short: [{vt_va:#x}, {vt_end:#x})")

    relocs: dict[int, tuple[str, int]] = {}
    for ridx in range(nreloc):
        r_fo = reloff + ridx * 8
        r_address, r_word = struct.unpack_from("<iI", obj_bytes, r_fo)
        r_extern = (r_word >> 27) & 1
        r_symnum = r_word & 0x00FFFFFF
        if r_extern and r_address >= 0 and r_symnum < symcount:
            relocs[r_address] = (sym_names[r_symnum], r_fo + 4)

    compiled: list[tuple[str, int, int]] = []
    for slot_va in range(vt_va + 16, vt_end, 8):
        r_off = slot_va - sva
        if r_off not in relocs:
            break
        raw_qword, = struct.unpack_from("<Q", obj_bytes, sfo + r_off)
        sym_nm, reloc_word_fo = relocs[r_off]
        compiled.append((sym_nm, raw_qword, reloc_word_fo))

    return compiled, vt_va, symoff, symcount, stroff


def load_native_ioservice_slots(ioservice_obj: Path | None = None) -> list[str]:
    """Return the slot symbol names of native IOService::__ZTV9IOService."""
    obj_path = Path(ioservice_obj) if ioservice_obj is not None else (OBJ_DIR / "iokit/DEVELOPMENT/IOService.cpo")
    compiled, _, _, _, _ = parse_object_vtable(obj_path.read_bytes(), "__ZTV9IOService")
    return [sym for sym, _, _ in compiled]


def kext_text_bounds(kc: Image, bundle_id: str) -> tuple[int, int]:
    """Return (start_va, end_va) for a fileset kext's __TEXT_EXEC (or __TEXT) segment."""
    if bundle_id not in kc.entries:
        raise KeyError(f"Kext bundle {bundle_id!r} not found in kernelcache fileset")
    _va, fileoff = kc.entries[bundle_id]
    kimg = Image(kc.data, at=fileoff)
    for seg_name in ("__TEXT_EXEC", "__TEXT"):
        for seg in kimg.segments:
            if seg["name"] == seg_name and seg["size"] > 0:
                return seg["va"], seg["va"] + seg["size"]
    raise ValueError(f"No executable text segment found for {bundle_id!r}")


def emit_bti_stubs_asm(
    func_bindings: dict[str, int],
    parent_vt_specs: list[tuple[str, list[tuple[str, int]]]] | None = None,
    slide: int = PRELINK_SLIDE,
) -> tuple[str, str]:
    """Emit (stubs_asm, abs_asm) for 24A446 arm64e BTI/B adapter stubs and N_ABS targets."""
    stubs_lines = [
        "// Auto-generated 24A446 (arm64e) BTI/B original-kext adapter stubs",
        ".text",
    ]
    abs_lines = [
        "// Auto-generated 24A446 (arm64e) N_ABS slid target symbols for relocate_original_stubs",
    ]
    for sym in sorted(func_bindings):
        va = func_bindings[sym]
        slid = ((va + slide) & ((1 << 64) - 1)) if va < _SLID_THRESHOLD else va
        stubs_lines.extend([
            ".p2align 2",
            f".globl {sym}",
            f"{sym}:",
            "    bti c",
            f"    b {sym}.original",
        ])
        abs_lines.extend([
            f".globl {sym}.original",
            f".set {sym}.original, 0x{slid:016x}",
        ])
    if parent_vt_specs:
        for vt_sym, specs in parent_vt_specs:
            stubs_lines.extend([
                "",
                ".section __DATA_CONST,__const",
                ".p2align 3",
                f".globl {vt_sym}",
                f"{vt_sym}:",
                "    .quad 0",
                "    .quad 0",
            ])
            for slot_sym, div in specs:
                stubs_lines.append(f"    .quad {slot_sym}@AUTH(ia, {div}, addr)")
    return "\n".join(stubs_lines) + "\n", "\n".join(abs_lines) + "\n"


def nm_undefined(obj_path: Path) -> set[str]:
    """Return undefined symbol names in obj_path using llvm-nm."""
    out = subprocess.check_output([llvm_tool("llvm-nm"), "-j", "-u", str(obj_path)], text=True)
    return {line.strip() for line in out.splitlines() if line.strip()}


def make_late_object(obj_path: Path, label: str) -> tuple[Path, str]:
    """Strip __DATA,__mod_init_func and globalize __GLOBAL__sub_I_<label> for late registration."""
    obj_p = Path(obj_path)
    nm_bin = llvm_tool("llvm-nm")
    nm_out = subprocess.check_output([nm_bin, "-j", "-U", str(obj_p)], text=True).splitlines()
    expected = f"__GLOBAL__sub_I_{label}"
    matches = [s.strip() for s in nm_out if s.strip() == expected]
    if not matches:
        matches = [s.strip() for s in nm_out if s.strip().startswith("__GLOBAL__sub_I_")]
    if len(matches) != 1:
        raise ValueError(f"Expected 1 __GLOBAL__sub_I_ symbol for {label!r} in {obj_p.name}, got {matches}")
    init_sym = matches[0]
    late_p = obj_p.with_suffix(".late.o")
    subprocess.run(
        [
            llvm_tool("llvm-objcopy"),
            "--remove-section=__DATA,__mod_init_func",
            f"--globalize-symbol={init_sym}",
            str(obj_p),
            str(late_p),
        ],
        check=True,
    )
    KERNEL_TARGET.check_object(late_p.read_bytes(), late_p.name)
    return late_p, init_sym


def make_archive(archive_path: Path, objs: list[Path]) -> Path:
    """Create a static archive from relocatable objects via llvm-ar."""
    arc_p = Path(archive_path)
    arc_p.parent.mkdir(parents=True, exist_ok=True)
    arc_p.unlink(missing_ok=True)
    subprocess.run([llvm_tool("llvm-ar"), "rcs", str(arc_p), *map(str, objs)], check=True)
    return arc_p
